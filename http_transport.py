"""模型请求共用的 HTTP 传输边界。

只允许 ``http`` / ``https``，并且不跟随重定向。模型端点来自用户配置，
但配置错误或远端返回 ``Location: file://`` / 跨主机地址时，不能把命令
上下文与 API key 继续送出去。

``urllib`` 的 ``timeout`` 是单次 socket 操作超时，不是整个请求的截止时间；
响应正文也必须分块读取并受总时限与字节上限约束，否则慢速滴流或超大响应
可以长期占住唯一的工作线程。
"""
from __future__ import annotations

import time
import urllib.request
from urllib.parse import urlsplit

# 模型只该返回很短的建议/审查 JSON；1 MiB 远高于实际需要，但能拦住失控响应。
MAX_HTTP_RESPONSE_BYTES = 1024 * 1024
_READ_CHUNK_BYTES = 64 * 1024


class HttpResponseTooLarge(ValueError):
    """模型响应超过本地硬上限。"""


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


def _set_response_timeout(response: object, timeout: float) -> None:
    """把剩余总时限压到当前 socket 上，让下一次阻塞读也会按时醒来。

    CPython 的 ``HTTPResponse`` 把 socket 挂在 ``fp.raw._sock``；少数测试替身
    没有这层结构，调用方仍会在每次分块后检查总 deadline。
    """
    remaining = max(0.001, float(timeout))
    fp = getattr(response, "fp", None)
    raw = getattr(fp, "raw", None)
    sock = getattr(raw, "_sock", None) or getattr(fp, "_sock", None)
    if sock is not None:
        sock.settimeout(remaining)


def read_http_body(response: object, *, timeout: float,
                   max_bytes: int = MAX_HTTP_RESPONSE_BYTES) -> bytes:
    """在总时限内读一个有大小上限的响应正文。

    真 ``HTTPResponse`` 走 ``read1``：每次最多做一次底层读取，读前把 socket
    超时改成剩余 deadline。没有 ``read1`` 的轻量测试替身才退回 ``read()``；
    生产路径不会走这个无界分支。
    """
    deadline = time.monotonic() + max(0.0, float(timeout))
    reader = getattr(response, "read1", None)
    if reader is None:
        data = response.read()
        if len(data) > max_bytes:
            raise HttpResponseTooLarge(
                f"模型响应超过 {max_bytes} 字节上限")
        return data

    chunks: list[bytes] = []
    total = 0
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("模型响应超过总时限")
        _set_response_timeout(response, remaining)
        want = min(_READ_CHUNK_BYTES, max_bytes + 1 - total)
        chunk = reader(want)
        if not chunk:
            return b"".join(chunks)
        total += len(chunk)
        if total > max_bytes:
            raise HttpResponseTooLarge(
                f"模型响应超过 {max_bytes} 字节上限")
        chunks.append(chunk)
