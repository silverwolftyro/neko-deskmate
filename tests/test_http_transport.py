"""模型 HTTP 传输边界：只允许 HTTP(S)，并且不跟随重定向。"""
from __future__ import annotations

import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from plugin.plugins.agent_deskmate.http_transport import open_http, validate_http_url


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
