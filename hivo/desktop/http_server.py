"""Loopback-only HTTP/SSE transport for the Studio desktop runtime."""

from __future__ import annotations

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
import os
from pathlib import Path
import re
import secrets
import sys
import threading
import time
from urllib.parse import SplitResult, parse_qs, unquote, urlsplit

from hivo.tools.base import atomic_write_bytes

from .protocol import HandshakeInfo, PROTOCOL_VERSION
from .runtime_service import MiniHivoDesktopService, ServiceError, utc_now

_MAX_BODY = 2 * 1024 * 1024
_STREAM_TTL = 90
_BOOTSTRAP_TTL = 90
_BOOTSTRAP_TICKET_ENV = "HIVO_STUDIO_BOOTSTRAP_TICKET"
_MAX_SEQ = (1 << 53) - 1
_LOOPBACK_ORIGIN = re.compile(r"http://(?:127\.0\.0\.1|localhost)(?::([0-9]{1,5}))?\Z")
_STUDIO_DIST = Path(__file__).resolve().parents[2] / "apps" / "studio" / "dist"
_ASSET_PART = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*\Z")
_STUDIO_ROOT_ICONS = frozenset({"hivo-icon.png", "hivo-icon.ico"})
_WIN_RESERVED = re.compile(r"(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])\Z", re.IGNORECASE)
_STUDIO_MIME = {
    ".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8", ".mjs": "text/javascript; charset=utf-8",
}
_PREVIEW_POLICY = (
    "sandbox allow-scripts; default-src 'none'; script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline'; img-src 'self' data:; font-src 'self'; "
    "base-uri 'none'; form-action 'none'; object-src 'none'"
)


def _allowed_origin(origin: str) -> bool:
    if origin in {"tauri://localhost", "http://tauri.localhost"}:
        return True
    match = _LOOPBACK_ORIGIN.fullmatch(origin)
    return bool(match and (match[1] is None or 1 <= int(match[1]) <= 65535))


def _matches(value: str, expected: str) -> bool:
    return secrets.compare_digest(value.encode("utf-8"), expected.encode("utf-8"))


class DesktopHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(
        self, service: MiniHivoDesktopService, *, host: str = "127.0.0.1", port: int = 0,
        auth_token: str | None = None, browser_bootstrap: bool = False, bootstrap_ticket: str | None = None,
    ) -> None:
        if host != "127.0.0.1":
            raise ValueError("The desktop server must bind to 127.0.0.1.")
        if auth_token is not None and (not auth_token or not auth_token.isascii() or not auth_token.isprintable()):
            raise ValueError("The authentication token must be printable ASCII.")
        self.service = service
        self.auth_token = auth_token if auth_token is not None else secrets.token_urlsafe(32)
        self.started_at = utc_now()
        if bootstrap_ticket is not None and (
            not re.fullmatch(r"[A-Za-z0-9_-]{43}", bootstrap_ticket) or _matches(bootstrap_ticket, self.auth_token)
        ):
            raise ValueError("Invalid browser bootstrap ticket.")
        self.browser_bootstrap = browser_bootstrap or bootstrap_ticket is not None
        self.stopping = threading.Event()
        self._token_lock = threading.Lock()
        self._bootstrap: tuple[str, float] | None = None
        if bootstrap_ticket is not None:
            self._bootstrap = (bootstrap_ticket, time.monotonic() + _BOOTSTRAP_TTL)
        self._stream_tokens: dict[str, tuple[str, float]] = {}
        super().__init__((host, port), _Handler)

    @property
    def handshake_info(self) -> HandshakeInfo:
        return HandshakeInfo(PROTOCOL_VERSION, self.server_port, os.getpid(), self.started_at, self.auth_token)

    def mint_bootstrap_ticket(self) -> str:
        with self._token_lock:
            ticket = secrets.token_urlsafe(32)
            self._bootstrap = (ticket, time.monotonic() + _BOOTSTRAP_TTL)
            return ticket

    def exchange_bootstrap_ticket(self, ticket: object) -> HandshakeInfo:
        with self._token_lock:
            if self._bootstrap is not None:
                expected, expires = self._bootstrap
                if time.monotonic() >= expires:
                    self._bootstrap = None
                elif isinstance(ticket, str) and len(ticket) == len(expected) and _matches(ticket, expected):
                    self._bootstrap = None
                    return self.handshake_info
        raise ServiceError(401, "Invalid or expired browser bootstrap ticket.")

    def mint_stream_token(self, session_id: str) -> str:
        self.service.require_session(session_id)
        with self._token_lock:
            now = time.monotonic()
            self._stream_tokens = {key: val for key, val in self._stream_tokens.items() if val[1] > now}
            if len(self._stream_tokens) >= 1024:
                raise ServiceError(429, "Too many active stream tokens.")
            token = secrets.token_urlsafe(32)
            self._stream_tokens[token] = (session_id, now + _STREAM_TTL)
            return token

    def accepts_stream_token(self, session_id: str, token: str) -> bool:
        with self._token_lock:
            entry = self._stream_tokens.get(token)
            return entry is not None and entry[0] == session_id and entry[1] > time.monotonic()

    def handle_error(self, request: object, client_address: object) -> None:
        # A client that vanishes mid-response is routine and must not print a traceback.
        if isinstance(sys.exc_info()[1], (ConnectionError, TimeoutError)):
            return
        super().handle_error(request, client_address)

    def server_close(self) -> None:
        self.stopping.set()
        self.service.wake_event_streams()
        super().server_close()


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: DesktopHTTPServer
    server_version = "MiniHivoStudio"
    sys_version = ""

    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(20)

    def log_message(self, format: str, *args: object) -> None:
        # Request paths may contain short-lived credentials.
        pass

    def _headers(self, status: int, content_type: str, length: int | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Vary", "Origin")
        if status == 401:
            self.send_header("WWW-Authenticate", "Bearer")
        if length is not None:
            self.send_header("Content-Length", str(length))
        origin = self.headers.get("Origin", "")
        if _allowed_origin(origin):
            self.send_header("Access-Control-Allow-Origin", origin)

    def _json(self, status: int, value: object) -> None:
        data = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
        self._headers(status, "application/json; charset=utf-8", len(data))
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(data)

    def _read_json(self) -> dict:
        lengths = self.headers.get_all("Content-Length") or []
        if self.headers.get("Transfer-Encoding") or len(lengths) > 1:
            raise ServiceError(400, "Unsupported request body framing.")
        raw_length = lengths[0] if lengths else "0"
        if not re.fullmatch(r"[0-9]{1,10}", raw_length):
            raise ServiceError(400, "Invalid Content-Length.")
        length = int(raw_length)
        if length > _MAX_BODY:
            raise ServiceError(413, "Request body is too large.")
        if not length:
            return {}
        try:
            raw = self.rfile.read(length)
            if len(raw) != length:
                raise ValueError("Incomplete body")
            value = json.loads(raw.decode("utf-8"))
            json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")
        except (ValueError, RecursionError):
            raise ServiceError(400, "Expected a UTF-8 JSON object.") from None
        if not isinstance(value, dict):
            raise ServiceError(400, "Expected a JSON object.")
        return value

    def _request_url(self) -> SplitResult:
        hosts = self.headers.get_all("Host") or []
        port = self.server.server_port
        if len(hosts) != 1 or hosts[0].lower() not in {
            "127.0.0.1", "localhost", f"127.0.0.1:{port}", f"localhost:{port}",
        }:
            raise ServiceError(400, "Invalid loopback Host header.")
        origin = self.headers.get("Origin")
        if origin is not None and not _allowed_origin(origin):
            raise ServiceError(403, "Origin is not allowed.")
        url = urlsplit(self.path)
        if url.scheme or url.netloc or not url.path.startswith("/"):
            raise ServiceError(404, "Route not found.")
        return url

    @staticmethod
    def _route(url: SplitResult) -> tuple[list[str], dict[str, list[str]]]:
        if not url.path.startswith("/api/"):
            raise ServiceError(404, "Route not found.")
        return url.path.split("/")[2:], parse_qs(url.query, keep_blank_values=True, max_num_fields=32)

    def _authorized(self, parts: list[str], query: dict[str, list[str]]) -> bool:
        expected = self.server.auth_token
        auth = self.headers.get("Authorization", "").split(None, 1)
        if _matches(self.headers.get("X-Hivo-Auth-Token", ""), expected) or (
            len(auth) == 2 and auth[0].lower() == "bearer" and _matches(auth[1], expected)
        ):
            return True
        if self.command == "GET" and len(parts) == 3 and parts[0] == "sessions" and parts[2] == "events":
            tokens = [*query.get("stream_token", ()), *query.get("token", ())]
            return len(tokens) == 1 and self.server.accepts_stream_token(parts[1], tokens[0])
        return False

    def do_OPTIONS(self) -> None:
        try:
            self._route(self._request_url())
            if not _allowed_origin(self.headers.get("Origin", "")):
                raise ServiceError(403, "Origin is not allowed.")
            self._headers(204, "text/plain", 0)
            self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, DELETE, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "X-Hivo-Auth-Token, Authorization, Content-Type, Last-Event-ID")
            self.send_header("Access-Control-Max-Age", "600")
            self.end_headers()
        except (ServiceError, ValueError) as exc:
            self._json(getattr(exc, "status", 400), {"error": str(exc)})

    def _handle(self) -> None:
        try:
            url = self._request_url()
            static = self.command == "GET" and not url.path.startswith("/api/")
            if not static:
                parts, query = self._route(url)
                if self.server.browser_bootstrap and self.command == "POST" and parts == ["bootstrap-exchange"]:
                    if query or self.headers.get_content_type() != "application/json":
                        raise ServiceError(400, "Expected a bootstrap ticket in the JSON request body.")
                    info = self.server.exchange_bootstrap_ticket(self._read_json().get("ticket"))
                    return self._json(200, info.to_dict())
                if not self._authorized(parts, query):
                    raise ServiceError(401, "Authentication required.")
            if self.command not in {"POST", "PUT"} and (self.headers.get("Content-Length", "0") != "0" or self.headers.get("Transfer-Encoding")):
                raise ServiceError(400, "This method does not accept a request body.")
            if static:
                return self._studio(url)
            body = self._read_json() if self.command in {"POST", "PUT"} else {}
            self._dispatch(parts, query, body)
        except (ConnectionError, TimeoutError):
            self.close_connection = True
        except (ServiceError, ValueError, UnicodeError) as exc:
            self.close_connection = True
            try:
                self._json(getattr(exc, "status", 400), {"error": str(exc), "code": getattr(exc, "code", "invalid_request")})
            except OSError:
                pass
        except Exception:
            self.close_connection = True
            try:
                self._json(500, {"error": "The desktop service could not complete the request.", "code": "internal_error"})
            except OSError:
                pass

    do_GET = do_POST = do_PUT = do_DELETE = _handle

    @staticmethod
    def _scalar(query: dict[str, list[str]], key: str, default: str = "") -> str:
        values = query.get(key, [default])
        if len(values) != 1:
            raise ServiceError(400, f"Specify {key} only once.")
        return values[0]

    def _dispatch(self, parts: list[str], query: dict[str, list[str]], body: dict) -> None:
        svc, method = self.server.service, self.command
        if method == "GET" and parts == ["health"]:
            return self._json(200, {"ok": True, "status": "ok", "protocol_version": PROTOCOL_VERSION, "pid": os.getpid()})
        if self.server.browser_bootstrap and method == "POST" and parts == ["bootstrap-ticket"]:
            return self._json(200, {"ticket": self.server.mint_bootstrap_ticket(), "expires_in": _BOOTSTRAP_TTL})
        if method == "GET" and parts == ["doctor"]:
            return self._json(200, svc.doctor())
        if method == "POST" and parts == ["settings", "models"]:
            return self._json(200, svc.discover_models(body))
        if parts == ["settings", "providers"]:
            if method == "GET":
                return self._json(200, svc.get_provider_settings())
            if method == "POST":
                return self._json(200, svc.set_provider_settings(body))
        if len(parts) == 2 and parts[0] == "provider-secrets":
            if method == "PUT":
                if "apiKey" in body and "api_key" in body:
                    raise ServiceError(400, "Specify only one API key field.")
                svc.register_provider_secret(parts[1], body.get("apiKey", body.get("api_key")))
                return self._json(200, {"configured": True})
            if method == "DELETE":
                svc.forget_provider_secret(parts[1])
                return self._json(200, {"configured": False})
        if parts == ["workspaces"]:
            if method == "GET":
                return self._json(200, {"workspaces": svc.list_workspaces()})
            if method == "POST":
                return self._json(200, svc.open_workspace(body.get("path")))
        if len(parts) >= 3 and parts[0] == "workspaces":
            wid, action, *rest = parts[1:]
            if method == "GET" and not rest and action == "files":
                return self._json(200, {"files": svc.list_files(wid)})
            if method == "GET" and not rest and action == "file":
                return self._json(200, svc.get_file(wid, self._scalar(query, "path")))
            if not rest:
                if method == "GET" and action == "git-status":
                    return self._json(200, svc.get_git_status(wid))
                if method == "GET" and action == "git-diff":
                    return self._json(200, svc.get_git_diff(wid))
                if method == "POST" and action == "command":
                    return self._json(200, svc.run_workspace_command(wid, body))
            if method == "GET" and action == "preview":
                return self._preview(wid, unquote("/".join(rest), errors="strict").removesuffix("/") or "index.html")
            if not rest and action == "sessions":
                if method == "GET":
                    return self._json(200, {"sessions": svc.list_sessions(wid)})
                if method == "POST":
                    return self._json(201, svc.create_session(wid, body.get("title")))
            if action == "memory":
                if not rest and method == "GET":
                    return self._json(200, {"memory": svc.list_memory(wid)})
                if not rest and method == "POST":
                    return self._json(201, svc.record_memory(wid, body))
                if method == "DELETE" and len(rest) <= 1:
                    return self._json(200, svc.delete_memory(wid, rest[0] if rest else None))
        if len(parts) >= 2 and parts[0] == "sessions":
            sid, *rest = parts[1:]
            if not rest and method == "GET":
                return self._json(200, svc.get_session(sid))
            if method == "GET" and rest == ["events"]:
                return self._events(sid, query)
            if method == "POST":
                if rest == ["stream-token"]:
                    token = self.server.mint_stream_token(sid)
                    return self._json(200, {"stream_token": token, "token": token, "expires_in": _STREAM_TTL})
                if rest == ["turns"]:
                    return self._json(202, svc.submit_turn(sid, body))
                if rest == ["control"]:
                    return self._json(200, svc.control(sid, body.get("action")))
                if len(rest) == 2 and rest[0] == "approvals":
                    return self._json(200, svc.resolve_approval(sid, rest[1], body))
                if rest == ["clarifications"]:
                    return self._json(200, svc.resolve_clarification(sid, body))
                if rest == ["rollback"]:
                    return self._json(200, svc.rollback(sid, body.get("checkpoint_id")))
        raise ServiceError(404, "Route not found.")

    def _events(self, sid: str, query: dict[str, list[str]]) -> None:
        cursor = self.headers.get("Last-Event-ID") or self._scalar(query, "after_seq")
        if cursor and (not re.fullmatch(r"[0-9]{1,16}", cursor) or int(cursor) > _MAX_SEQ):
            raise ServiceError(400, "Invalid SSE cursor.")
        after = int(cursor) if cursor else 0
        high_water = self.server.service.require_session(sid)["seq"]
        if after > high_water:
            raise ServiceError(400, "SSE cursor is ahead of this session.")
        self.close_connection = True
        self._headers(200, "text/event-stream; charset=utf-8")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        try:
            self.end_headers()
            self.wfile.write(b": connected\n\n")
            self.wfile.flush()
            for batch in self.server.service.event_batches(
                sid, after, ephemeral_after=high_water if cursor else after,
                stop=self.server.stopping.is_set,
            ):
                if not batch:
                    self.wfile.write(b": heartbeat\n\n")
                for event in batch:
                    data = json.dumps(event, ensure_ascii=False, separators=(",", ":"))
                    frame = f"id: {event['seq']}\nevent: {event['type']}\ndata: {data}\n\n"
                    self.wfile.write(frame.encode("utf-8"))
                self.wfile.flush()
        except (OSError, ServiceError):
            pass

    def _studio(self, url: SplitResult) -> None:
        index = url.path == "/"
        parts = ["index.html"] if index else unquote(url.path[1:], errors="strict").split("/")
        if not (index or (len(parts) > 1 and parts[0] == "assets")
                or (len(parts) == 1 and (parts[0].startswith("favicon") or parts[0] in _STUDIO_ROOT_ICONS))) or any(
            not _ASSET_PART.fullmatch(part)
            or part.endswith(".")
            or _WIN_RESERVED.fullmatch(part.split(".", 1)[0]) is not None
            for part in parts
        ):
            raise ServiceError(404, "Route not found.")
        path = _STUDIO_DIST.joinpath(*parts)
        try:
            if path.resolve(strict=True) != path or not path.is_file():
                raise FileNotFoundError
            data = path.read_bytes()
        except (OSError, RuntimeError):
            raise ServiceError(404, "Studio asset not found.") from None

        content_type = _STUDIO_MIME.get(path.suffix.lower()) or mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        self._headers(200, content_type, len(data))
        self.send_header("X-Frame-Options", "DENY")
        self.end_headers()
        self.wfile.write(data)

    def _preview(self, wid: str, path: str) -> None:
        content, content_type = self.server.service.preview_file(wid, path)
        self._headers(200, content_type, len(content))
        self.send_header("Content-Security-Policy", _PREVIEW_POLICY)
        self.send_header("Cross-Origin-Resource-Policy", "same-site")
        self.end_headers()
        self.wfile.write(content)


def create_server(
    service: MiniHivoDesktopService, *, host: str = "127.0.0.1", port: int = 0,
    auth_token: str | None = None, browser_bootstrap: bool = False, bootstrap_ticket: str | None = None,
) -> DesktopHTTPServer:
    return DesktopHTTPServer(service, host=host, port=port, auth_token=auth_token,
                             browser_bootstrap=browser_bootstrap, bootstrap_ticket=bootstrap_ticket)


def write_handshake(path: str | Path, info: HandshakeInfo) -> None:
    target = Path(path).absolute()
    target.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_bytes(target, json.dumps(info.to_dict(), separators=(",", ":")).encode("utf-8"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", choices=("127.0.0.1",), default="127.0.0.1")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--handshake-file", type=Path, required=True)
    parser.add_argument("--app-data-dir", type=Path, required=True)
    parser.add_argument("--allow-browser-bootstrap", "--browser-bootstrap", action="store_true",
                        help="Enable single-use browser tickets via authenticated POST /api/bootstrap-ticket.")
    args = parser.parse_args(argv)
    if not 0 <= args.port <= 65535:
        parser.error("--port must be between 0 and 65535")
    ticket = os.environ.pop(_BOOTSTRAP_TICKET_ENV, None)
    with MiniHivoDesktopService(args.app_data_dir) as service, create_server(
        service, host=args.host, port=args.port, browser_bootstrap=args.allow_browser_bootstrap, bootstrap_ticket=ticket,
    ) as server:
        write_handshake(args.handshake_file, server.handshake_info)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
