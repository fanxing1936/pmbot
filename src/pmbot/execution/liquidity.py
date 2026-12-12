"""模拟盘的“已吃掉的挂单”记录。

真实下单后，被我们吃掉的那几档挂单就没了；模拟盘不会真的改动盘口，
如果不记下来，同一个套利机会会被每分钟重复“买到”一次，模拟收益会虚高。
这里记录模拟成交吃掉的数量，从之后拉到的盘口里扣掉：
- 只要这一价位一直挂在真实盘口上，就认为还是被我们吃掉的那批挂单，持续扣掉
- 这一价位从真实盘口消失过（被别人吃掉 / 撤单）之后，再出现的挂单才算新的流动性
- 另有一个很长的上限（默认 24 小时），防止记录无限累积
宁可保守：即使对手方在同一价位补了单，也当作没有。
"""
from __future__ import annotations

import json
import time
from dataclasses import replace
from pathlib import Path

from ..data.books import Book

TTL_SEC = 86400


class ConsumedLiquidity:
    def __init__(self, ttl: float = TTL_SEC, path: Path | None = None):
        self.ttl = ttl
        self.path = path   # 存到文件，引擎重启后记录不丢
        self._q: dict[tuple[str, str, float], list[tuple[float, float]]] = {}   # (token, side, price) -> [(ts, qty)]
        if path and path.exists():
            try:
                for k, v in json.loads(path.read_text(encoding="utf-8")).items():
                    t, side, p = k.split("|")
                    self._q[(t, side, float(p))] = [tuple(x) for x in v]
            except (OSError, ValueError):
                pass

    def _save(self) -> None:
        if not self.path:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            data = {f"{t}|{side}|{p}": v for (t, side, p), v in self._q.items()}
            self.path.write_text(json.dumps(data), encoding="utf-8")
        except OSError:
            pass

    def record(self, token: str, side: str, price: float, qty: float, ts: float | None = None) -> None:
        if qty > 0:
            self._q.setdefault((token, side, round(price, 6)), []).append((ts or time.time(), qty))
            self._save()

    def _used(self, token: str, side: str, price: float, now: float) -> float:
        k = (token, side, round(price, 6))
        lst = [x for x in self._q.get(k, []) if now - x[0] < self.ttl]
        if lst:
            self._q[k] = lst
        else:
            self._q.pop(k, None)
        return sum(q for _, q in lst)

    def apply(self, book: Book | None, now: float | None = None) -> Book | None:
        if book is None or not self._q:
            return book
        now = now or time.time()

        # 记录过的价位如果已经从真实盘口消失，说明那批挂单没了，以后同价位的新挂单不再扣
        for side, levels in (("BUY", book.asks), ("SELL", book.bids)):
            present = {round(p, 6) for p, _ in levels}
            gone = [k for k in self._q if k[0] == book.token and k[1] == side and k[2] not in present]
            for k in gone:
                del self._q[k]
            if gone:
                self._save()

        def adj(levels, side):
            out = []
            for p, s in levels:
                left = s - self._used(book.token, side, p, now)
                if left > 1e-9:
                    out.append((p, left))
            return out

        return replace(book, asks=adj(book.asks, "BUY"), bids=adj(book.bids, "SELL"))

    def apply_all(self, books: dict[str, Book]) -> dict[str, Book]:
        if not self._q:
            return books
        now = time.time()
        return {t: self.apply(b, now) for t, b in books.items()}

    def record_fill(self, book: Book, side: str, limit: float, shares: float) -> None:
        """按和 simulate_fill 相同的撮合顺序，记下吃掉了哪些档位。"""
        levels = book.asks if side == "BUY" else book.bids
        left = shares
        for p, s in levels:
            if (side == "BUY" and p > limit + 1e-12) or (side == "SELL" and p < limit - 1e-12) or left <= 1e-9:
                break
            q = min(left, s)
            self.record(book.token, side, p, q)
            left -= q
