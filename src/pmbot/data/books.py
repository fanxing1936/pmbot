"""批量拉取 CLOB 盘口，并整理成"最优价在前"的档位列表。"""
from __future__ import annotations

import logging
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from ..http import CLOB, Http

log = logging.getLogger(__name__)


@dataclass
class Book:
    token: str
    asks: list[tuple[float, float]]   # 价格从低到高
    bids: list[tuple[float, float]]   # 价格从高到低
    ts_ms: int
    min_size: float
    tick: float


def _levels(raw, reverse: bool) -> list[tuple[float, float]]:
    lv = [(float(x["price"]), float(x["size"])) for x in raw or [] if float(x["size"]) > 0]
    lv.sort(key=lambda t: t[0], reverse=reverse)
    return lv


def parse_book(b: dict) -> Book:
    return Book(
        token=b.get("asset_id", ""),
        asks=_levels(b.get("asks"), reverse=False),
        bids=_levels(b.get("bids"), reverse=True),
        ts_ms=int(b.get("timestamp") or 0),
        min_size=float(b.get("min_order_size") or 0),
        tick=float(b.get("tick_size") or 0.01),
    )


def fetch_books(http: Http, tokens: list[str], chunk: int = 200, workers: int = 4,
                strict: bool = False) -> dict[str, Book]:
    """返回 token -> Book。没有挂单的 token 不会出现在结果里。

    strict=True：有任何一批没拉到就抛 RuntimeError，避免把"断网"误当成"没有挂单"。
    """
    chunks = [tokens[i:i + chunk] for i in range(0, len(tokens), chunk)]

    def one(ch: list[str]) -> list[dict]:
        try:
            return http.post(f"{CLOB}/books", json=[{"token_id": t} for t in ch]) or []
        except RuntimeError as e:
            if strict:
                raise
            log.warning("盘口批次失败：%s", e)
            return []

    out: dict[str, Book] = {}
    t0 = time.monotonic()
    with ThreadPoolExecutor(max_workers=workers) as ex:
        for res in ex.map(one, chunks):
            for b in res:
                bk = parse_book(b)
                out[bk.token] = bk
    log.debug("拉取 %d 个盘口，用时 %.2fs", len(out), time.monotonic() - t0)
    return out
