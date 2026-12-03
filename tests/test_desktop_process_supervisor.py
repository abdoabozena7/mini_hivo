"""Offline functional checks with real sockets and isolated fixture subprocesses."""

from __future__ import annotations

from contextlib import nullcontext, redirect_stdout
import http.client
import io
import json
import os
from pathlib import Path
import signal
import socket
import sys
import tempfile
import time
import unittest
from unittest import mock

from hivo.desktop.process_supervisor import ManagedServiceProcess, Win32JobObject, spawn_managed_process
from hivo.desktop.protocol import HandshakeInfo, PROTOCOL_VERSION
from scripts import launch_studio

_MOCK_HTTP_SERVER = r"""
import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys

TOKEN = 'fixture-local-token'


def worker(app_dir, role):
    if os.name != 'nt':
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    if role == 'child':
        subprocess.Popen([sys.executable, __file__, 'worker', str(app_dir), 'grandchild'])
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        listener.listen()
        listener.settimeout(30)
        (app_dir / (role + '.json')).write_text(json.dumps({
            'port': listener.getsockname()[1], 'pid': os.getpid(),
        }), encoding='utf-8')
        with listener.accept()[0] as connection:
            connection.settimeout(30)
            connection.sendall(str(os.getpid()).encode('ascii') + b'\n')
            connection.recv(1)


if sys.argv[1] == 'worker':
    worker(Path(sys.argv[2]), sys.argv[3])
    sys.exit()

parser = argparse.ArgumentParser()
parser.add_argument('--host', required=True, choices=['127.0.0.1'])
parser.add_argument('--port', type=int, required=True)
parser.add_argument('--handshake-file', type=Path, required=True)
parser.add_argument('--app-data-dir', type=Path, required=True)
args = parser.parse_args()
fixture = json.loads((args.app_data_dir / 'fixture.json').read_text(encoding='utf-8'))


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path != '/api/health':
            code = 404
        elif self.headers.get('x-hivo-auth-token') != TOKEN:
            code = 401
        else:
            (args.app_data_dir / 'authenticated-health').touch()
            code = 503 if fixture['mode'] == 'unhealthy' else 200
        self.send_response(code)
        self.send_header('Content-Length', '0')
        self.end_headers()

    def log_message(self, *_):
        pass


with ThreadingHTTPServer((args.host, args.port), Handler) as server:
    handshake = {
        'protocol_version': fixture['version'], 'port': server.server_port, 'pid': os.getpid(),
        'started_at': '2026-01-01T00:00:00Z', 'auth_token': TOKEN,
    }
    (args.app_data_dir / 'endpoint.json').write_text(json.dumps({
        'pid': os.getpid(), 'port': server.server_port, 'requested_port': args.port,
    }), encoding='utf-8')
    if fixture['mode'] == 'tree':
        subprocess.Popen([sys.executable, __file__, 'worker', str(args.app_data_dir), 'child'])
    args.handshake_file.write_text(json.dumps(handshake), encoding='utf-8')
    server.serve_forever()
"""


class DesktopProcessSupervisorTests(unittest.TestCase):
    def setUp(self):
        self.sandbox = Path(self.enterContext(tempfile.TemporaryDirectory(
            dir=Path.cwd(), prefix=".studio-supervisor-test-",
        )))
        desktop = self.sandbox / "hivo" / "desktop"
        desktop.mkdir(parents=True)
        (desktop.parent / "__init__.py").touch()
        (desktop / "__init__.py").touch()
        (desktop / "http_server.py").write_text(_MOCK_HTTP_SERVER, encoding="utf-8")
        self.app_data = self.sandbox / "appdata"
        self.app_data.mkdir()

    def configure(self, mode="ready", version=PROTOCOL_VERSION):
        (self.app_data / "fixture.json").write_text(
            json.dumps({"mode": mode, "version": version}), encoding="utf-8",
        )

    def new_service(self, **kwargs):
        service = ManagedServiceProcess(app_data_dir=self.app_data, cwd=self.sandbox, **kwargs)
        self.addCleanup(service.stop)
        return service

    def metadata(self, filename):
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            try:
                return json.loads((self.app_data / filename).read_text(encoding="utf-8"))
            except (FileNotFoundError, json.JSONDecodeError):
                time.sleep(0.025)
        self.fail(f"Fixture did not publish {filename}")

    def assert_endpoint_closed(self):
        port = self.metadata("endpoint.json")["port"]
        with self.assertRaises(OSError), socket.create_connection(("127.0.0.1", port), timeout=0.25):
            pass

    def test_port_zero_discovers_authenticated_health(self):
        self.configure()
        service = self.new_service().start()
        endpoint = self.metadata("endpoint.json")
        self.assertEqual(endpoint["requested_port"], 0)
        self.assertIsInstance(service.handshake, HandshakeInfo)
        self.assertEqual(service.handshake.pid, endpoint["pid"])
        self.assertEqual(service.base_url, f"http://127.0.0.1:{endpoint['port']}")
        self.assertTrue((self.app_data / "authenticated-health").is_file())

        connection = http.client.HTTPConnection("127.0.0.1", endpoint["port"], timeout=1.0)
        self.addCleanup(connection.close)
        connection.request("GET", "/api/health")
        self.assertEqual(connection.getresponse().status, 401)

    def test_version_mismatch_is_rejected_before_health(self):
        self.configure(version="999.0.0")
        service = self.new_service()
        with self.assertRaisesRegex(ValueError, "protocol_version"):
            service.start()
        self.assertFalse(service.is_alive())
        self.assertIsNone(service.base_url)
        self.assertFalse(service.handshake_path.exists())
        self.assertFalse((self.app_data / "authenticated-health").exists())
        self.assert_endpoint_closed()

    def test_timeout_unhealthy_service_is_reaped(self):
        self.configure(mode="unhealthy")
        service = self.new_service(startup_timeout_sec=8.0)
        with self.assertRaisesRegex(TimeoutError, "authenticated health"):
            service.start()
        self.assertTrue((self.app_data / "authenticated-health").is_file())
        self.assertFalse(service.is_alive())
        self.assertIsNone(service.handshake)
        self.assertFalse(service.handshake_path.parent.exists())
        self.assert_endpoint_closed()

    def test_stop_reaps_child_and_grandchild(self):
        modes = ((False, True), (True, False), (True, True)) if os.name == "nt" else ((False, True),)
        for fallback, exited in modes:
            with self.subTest(fallback=fallback, root_exited=exited):
                self.configure(mode="tree")
                patch = mock.patch.object(
                    Win32JobObject, "assign", side_effect=PermissionError("nested job denied"),
                ) if fallback else nullcontext()
                for role in ("child", "grandchild"):
                    (self.app_data / f"{role}.json").unlink(missing_ok=True)
                service = self.new_service()
                with patch:
                    service.start()
                self.assertTrue(service.is_alive())
                workers = []
                for role in ("child", "grandchild"):
                    worker = self.metadata(f"{role}.json")
                    conn = socket.create_connection(("127.0.0.1", worker["port"]), timeout=5.0)
                    self.addCleanup(conn.close)
                    with conn.makefile("rb") as reader:
                        self.assertEqual(reader.readline(), f"{worker['pid']}\n".encode("ascii"))
                    workers.append(conn)
                if exited:
                    # Even if the service has already exited, owned descendants must die.
                    service._proc.kill()
                    service._proc.wait(timeout=5.0)
                service.stop(timeout_sec=1.0)
                self.assertFalse(service.is_alive())
                for conn in workers:
                    try:
                        self.assertEqual(conn.recv(1), b"")
                    except ConnectionResetError:
                        pass

    def test_stop_is_idempotent_and_preserves_app_data(self):
        self.configure()
        handshake_path = self.sandbox / "connection.json"
        service = self.new_service(handshake_path=handshake_path).start()
        self.assertTrue(handshake_path.is_file())
        service.stop()
        service.stop(timeout_sec=0)
        self.assertFalse(handshake_path.exists())
        self.assertFalse(service.is_alive())
        self.assertIsNone(service.handshake)
        self.assertTrue((self.app_data / "fixture.json").is_file())
        self.assert_endpoint_closed()

    def test_existing_handshake_is_not_reused_or_removed(self):
        self.configure()
        path = self.sandbox / "connection.json"
        path.write_text("existing data", encoding="utf-8")
        service = self.new_service(handshake_path=path)
        with self.assertRaises(FileExistsError):
            service.start()
        self.assertEqual(path.read_text(encoding="utf-8"), "existing data")
        self.assertFalse((self.app_data / "endpoint.json").exists())

    def test_headless_launcher_prints_readiness_and_stops(self):
        self.configure()
        stdout = io.StringIO()
        with mock.patch.object(launch_studio, "ROOT", self.sandbox), redirect_stdout(stdout):
            code = launch_studio.main(["--headless-check", "--port", "0", "--app-data-dir", str(self.app_data)])
        self.assertEqual(code, 0)
        endpoint = self.metadata("endpoint.json")
        self.assertEqual(json.loads(stdout.getvalue()), {
            "ready": True, "protocol_version": PROTOCOL_VERSION,
            "base_url": f"http://127.0.0.1:{endpoint['port']}",
            "port": endpoint["port"], "pid": endpoint["pid"],
        })
        self.assertFalse(list(self.app_data.glob(".studio-session-*")))
        self.assert_endpoint_closed()


    def test_signal_while_starting_ui_reaps_frontend_and_service(self):
        self.configure()
        frontend = []

        def start_ui(command, **kwargs):
            proc, job = spawn_managed_process(command, **kwargs)
            frontend.append(proc)
            signal.raise_signal(signal.SIGTERM)
            return proc, job

        with (
            mock.patch.object(launch_studio, "ROOT", self.sandbox),
            mock.patch.object(launch_studio, "STUDIO", self.sandbox),
            mock.patch.object(launch_studio, "_web_command", return_value=[
                sys.executable, "-c", "import time; time.sleep(120)",
            ]),
            mock.patch.object(launch_studio, "spawn_managed_process", side_effect=start_ui),
        ):
            code = launch_studio.main(["--web", "--app-data-dir", str(self.app_data)])
        self.assertEqual(code, 128 + signal.SIGTERM)
        self.assertEqual(len(frontend), 1)
        self.assertIsNotNone(frontend[0].poll())
        self.assertFalse(list(self.app_data.glob(".studio-session-*")))
        self.assert_endpoint_closed()


if __name__ == "__main__":
    unittest.main()
