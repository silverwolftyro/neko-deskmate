"""模型请求共用的 HTTP 传输边界。

只允许 ``http`` / ``https``，并且不跟随重定向。模型端点来自用户配置，
但配置错误或远端返回 ``Location: file://`` / 跨主机地址时，不能把命令
上下文与 API key 继续送出去。
"""
from __future__ import annotations

import urllib.request
from urllib.parse import urlsplit


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def validate_http_url(url: str) -> str:
    """返回合法的 HTTP(S) URL；其他 scheme 或空 host 直接拒绝。"""
    text = str(url or "").strip()
    try:
        parsed = urlsplit(text)
    except ValueError as exc:
        raise ValueError("base_url 必须是有效的 http(s) 地址") from exc
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("base_url 必须是有效的 http(s) 地址")
    return text


def open_http(request: urllib.request.Request, *, timeout: float):
    """发请求，禁止重定向；调用方继续按原有 HTTP 错误档位处理。"""
    validate_http_url(request.full_url)
    return _OPENER.open(request, timeout=timeout)
