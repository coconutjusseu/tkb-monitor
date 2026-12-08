# -*- coding: utf-8 -*-
"""HTTP 抓取层：超时、重试、退避、gzip、编码兜底。只做"拿到 HTML 字符串"这一件事。"""
from __future__ import annotations

import gzip
import http.client
import random
import socket
import ssl
import time
import urllib.error
import urllib.request
import zlib


class FetchError(Exception):
    """抓取失败。retryable=False 表示重试也没用（如 404/403）。"""

    def __init__(self, message: str, status: int | None = None, retryable: bool = True):
        super().__init__(message)
        self.status = status
        self.retryable = retryable

    @property
    def is_block(self) -> bool:
        """疑似被风控/限流。"""
        return self.status in (403, 429, 503)


def _decode(raw: bytes, headers) -> str:
    enc = (headers.get("Content-Encoding") or "").lower()
    if "gzip" in enc:
        try:
            raw = gzip.decompress(raw)
        except OSError:
            pass
    elif "deflate" in enc:
        try:
            raw = zlib.decompress(raw, -zlib.MAX_WBITS)
        except zlib.error:
            pass
    ctype = headers.get("Content-Type") or ""
    charset = "utf-8"
    if "charset=" in ctype:
        charset = ctype.split("charset=")[-1].split(";")[0].strip() or "utf-8"
    try:
        return raw.decode(charset, "replace")
    except LookupError:
        return raw.decode("utf-8", "replace")


def http_get(
    url: str,
    *,
    timeout: int = 20,
    retries: int = 3,
    backoff: list[int] | None = None,
    user_agent: str = "Mozilla/5.0",
    referer: str = "https://www.ticketbay.co.kr/",
    logger=None,
) -> str:
    """GET 一个页面并返回文本。重试耗尽后抛 FetchError。"""
    backoff = backoff or [2, 6, 15]
    headers = {
        "User-Agent": user_agent,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
        "Accept-Language": "ko-KR,ko;q=0.9,en;q=0.8",
        "Accept-Encoding": "gzip, deflate",
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
        "Referer": referer,
        "Upgrade-Insecure-Requests": "1",
    }
    last: FetchError | None = None

    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(url, headers=headers)
            ctx = ssl.create_default_context()
            with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
                raw = resp.read()
                return _decode(raw, resp.headers)

        except urllib.error.HTTPError as e:
            retryable = e.code in (408, 425, 429, 500, 502, 503, 504) or e.code >= 500
            last = FetchError(f"HTTP {e.code} {e.reason}", status=e.code, retryable=retryable)
            if not retryable:
                raise last from e

        except (urllib.error.URLError, socket.timeout, TimeoutError) as e:
            reason = getattr(e, "reason", e)
            last = FetchError(f"网络不可达/超时: {reason}")
        except (ssl.SSLError, http.client.HTTPException, ConnectionError, OSError) as e:
            last = FetchError(f"连接异常: {type(e).__name__}: {e}")

        if attempt < retries:
            wait = backoff[min(attempt - 1, len(backoff) - 1)] + random.uniform(0, 1.5)
            if logger:
                logger.warning("第 %d/%d 次抓取失败（%s），%.1fs 后重试", attempt, retries, last, wait)
            time.sleep(wait)

    assert last is not None
    raise last


def http_post_json(url: str, payload: dict, *, timeout: int = 15, logger=None) -> tuple[int, str]:
    """POST JSON，用于 webhook 通知。返回 (status, body)，失败抛 FetchError。"""
    import json as _json

    body = _json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json; charset=utf-8", "User-Agent": "ticket-monitor/1.0"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")[:500]
    except Exception as e:  # noqa: BLE001
        raise FetchError(f"通知请求失败: {type(e).__name__}: {e}") from e
