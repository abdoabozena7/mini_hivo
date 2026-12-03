"""Offline regression tests for Chromium errors and the workspace HTTP boundary."""

from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from urllib.parse import urlsplit

from hivo.desktop.web_verifier import WebBehavioralVerifier, _serve_workspace


class WebVerifierChromiumAuditTests(TestCase):
    def setUp(self) -> None:
        fixtures = TemporaryDirectory(dir=".", prefix=".audit-webverify-")
        self.addCleanup(fixtures.cleanup)
        self.fixture_root = Path(fixtures.name).resolve()
        self.workspace = self.fixture_root / "workspace"
        self.workspace.mkdir()

    def _verify_broken_page(self, script: str) -> dict:
        (self.workspace / "index.html").write_text(
            f'<!doctype html><html lang="en"><head><title>Fixture</title></head>'
            f'<body><main>Visible workspace page</main>{script}</body></html>',
            encoding="utf-8",
        )
        result = WebBehavioralVerifier(self.workspace).verify()
        self.assertEqual(result.status, "verified_failed", result.to_dict())
        self.assertTrue(result.details["browser_checks_ran"])
        self.assertEqual(result.details["http_statuses"], [200])
        return result.details

    def test_missing_script_fails_with_local_http_404(self) -> None:
        details = self._verify_broken_page('<script src="./missing.js"></script>')
        self.assertIn("HTTP 404: /missing.js", details["failed_local_requests"])

    def test_console_error_fails_without_a_page_or_request_error(self) -> None:
        details = self._verify_broken_page('<script>console.error("boom")</script>')
        self.assertIn("boom", details["console_errors"])
        self.assertEqual(details["page_errors"], [])
        self.assertEqual(details["failed_local_requests"], [])

    def test_loopback_server_denies_outside_workspace_read(self) -> None:
        public = b"<p>Public fixture</p>"
        outside = b"Outside workspace fixture"
        (self.workspace / "index.html").write_bytes(public)
        (self.fixture_root / "secret").write_bytes(outside)

        with _serve_workspace(self.workspace) as origin:
            endpoint = urlsplit(origin)
            self.assertEqual(endpoint.hostname, "127.0.0.1")
            with closing(HTTPConnection(endpoint.netloc, timeout=5)) as connection:
                connection.request("GET", "/index.html")
                with connection.getresponse() as response:
                    self.assertEqual(response.status, 200)
                    self.assertEqual(response.read(), public)

                # HTTPConnection preserves the dot segments in the request target.
                connection.request("GET", "/../secret")
                with connection.getresponse() as response:
                    self.assertIn(response.status, (403, 404))
                    self.assertNotIn(outside, response.read())
