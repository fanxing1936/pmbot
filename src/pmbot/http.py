"""带重试和退避的 HTTP 客户端（本机网络到 Polymarket 偶尔会 TLS 断连）。"""
from __future__ import annotations

import logging
import random
import time
from typing import Any

import httpx

log = logging.getLogger(__name__)

GAMMA = "https://gamma-api.polymarket.com"
CLOB = "https://clob.polymarket.com"


class Http:
    def __init__(self, timeout: float = 30, attempts: int = 5):
        self.attempts = attempts
        # httpx 会自动带 Accept-Encoding: gzip；Gamma 的大分页要求 gzip
        self.client = httpx.Client(
            timeout=timeout,
            transport=httpx.HTTPTransport(retries=2),
            headers={"User-Agent": "pmbot-scanner/0.1"},
        )

    def _do(self, method: str, url: str, **kw: Any) -> Any:
        last: Exception | None = None
        for i in range(self.attempts):
            try:
                r = self.client.request(method, url, **kw)
                if r.status_code == 429 or r.status_code >= 500:
                    raise httpx.HTTPStatusError(f"HTTP {r.status_code}", request=r.request, response=r)
                r.raise_for_status()
                return r.json()
            except (httpx.HTTPError, ValueError) as e:
                last = e
                delay = min(10.0, 0.5 * 2**i) + random.random() * 0.3
                log.debug("%s %s 失败（%s），%.1fs 后重试", method, url, e, delay)
                time.sleep(delay)
        raise RuntimeError(f"{method} {url} 重试 {self.attempts} 次仍失败: {last}")

    def get(self, url: str, **kw: Any) -> Any:
        return self._do("GET", url, **kw)

    def post(self, url: str, **kw: Any) -> Any:
        return self._do("POST", url, **kw)

    def close(self) -> None:
        self.client.close()
