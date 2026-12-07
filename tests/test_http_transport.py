"""模型 HTTP 传输边界：只允许 HTTP(S)，并且不跟随重定向。"""
from __future__ import annotations

import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from plugin.plugins.agent_deskmate.http_transport import (
    HttpResponseTooLarge,
    open_http,
    read_http_body,
    validate_http_url,
)


@pytest.mark.parametrize("url", [
    "http://127.0.0.1:8080/v1",
    "https://example.invalid/api",
])
def test_http_urls_are_accepted(url: str) -> None:
    assert validate_http_url(url) == url


@pytest.mark.parametrize("url", [
    "file:///etc/passwd",
    "ftp://example.invalid/file",
    "not-a-url",
    "https:///missing-host",
])
def test_non_http_urls_are_rejected(url: str) -> None:
    with pytest.raises(ValueError, match="http"):
        validate_http_url(url)


def test_redirect_is_not_followed() -> None:
    paths: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            paths.append(self.path)
            self.send_response(302)
            self.send_header("Location", "/final")
            self.end_headers()

        def log_message(self, *_args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        request = urllib.request.Request(
            f"http://127.0.0.1:{server.server_port}/start", method="GET")
        with pytest.raises(urllib.error.HTTPError) as caught:
            open_http(request, timeout=5)
        assert caught.value.code == 302
        assert paths == ["/start"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_response_body_is_bounded_by_size() -> None:
    class Response:
        def __init__(self) -> None:
            self.sent = False

        def read1(self, _size: int) -> bytes:
            if self.sent:
                return b""
            self.sent = True
            return b"x" * 65

    with pytest.raises(HttpResponseTooLarge, match="64"):
        read_http_body(Response(), timeout=1, max_bytes=64)


def test_response_body_has_a_total_deadline() -> None:
    class Response:
        def read1(self, _size: int) -> bytes:
            time.sleep(0.02)
            return b"x"

    with pytest.raises(TimeoutError, match="总时限"):
        read_http_body(Response(), timeout=0.05)


def test_lightweight_response_without_read1_still_has_a_size_limit() -> None:
    class Response:
        def read(self) -> bytes:
            return b"x" * 65

    with pytest.raises(HttpResponseTooLarge, match="64"):
        read_http_body(Response(), timeout=1, max_bytes=64)


def test_real_slow_response_is_cut_off_by_total_deadline() -> None:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Length", "10")
            self.end_headers()
            try:
                for _ in range(10):
                    self.wfile.write(b"x")
                    self.wfile.flush()
                    time.sleep(0.04)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def log_message(self, *_args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        request = urllib.request.Request(
            f"http://127.0.0.1:{server.server_port}/slow", method="GET")
        with open_http(request, timeout=1) as response:
            with pytest.raises(TimeoutError):
                read_http_body(response, timeout=0.1)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
