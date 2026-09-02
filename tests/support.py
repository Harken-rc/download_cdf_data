from __future__ import annotations

import socket
import threading
import unittest
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock


class OfflineTestCase(unittest.TestCase):
    """Fail immediately if production code tries to reach a public host."""

    def setUp(self) -> None:
        super().setUp()
        real_create_connection = socket.create_connection

        def loopback_only(address, *args, **kwargs):
            host = address[0]
            if host not in {"127.0.0.1", "localhost", "::1"}:
                raise AssertionError(f"test attempted non-loopback network access: {host}")
            return real_create_connection(address, *args, **kwargs)

        patcher = mock.patch("socket.create_connection", side_effect=loopback_only)
        patcher.start()
        self.addCleanup(patcher.stop)


class _CallbackHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        self.server.callback(self)  # type: ignore[attr-defined]

    def log_message(self, _format: str, *args) -> None:
        return


class LocalHTTPServer:
    """Tiny loopback-only HTTP server with a per-test response callback."""

    def __init__(self, callback: Callable[[BaseHTTPRequestHandler], None]):
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _CallbackHandler)
        self._server.daemon_threads = True
        self._server.callback = callback  # type: ignore[attr-defined]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}/data.cdf"

    def __enter__(self) -> "LocalHTTPServer":
        self._thread.start()
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2)


def send_response(
    handler: BaseHTTPRequestHandler,
    status: int,
    body: bytes,
    *,
    content_type: str = "application/octet-stream",
    content_length: int | None = None,
    extra_headers: dict[str, str] | None = None,
) -> None:
    handler.send_response(status)
    handler.send_header("Content-Type", content_type)
    handler.send_header("Content-Length", str(len(body) if content_length is None else content_length))
    for key, value in (extra_headers or {}).items():
        handler.send_header(key, value)
    handler.end_headers()
    if body:
        handler.wfile.write(body)
        handler.wfile.flush()


