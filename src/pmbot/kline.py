"""K 线数据：把时间序列聚合成 OHLC，并从各数据源读取。

数据源：
- 账户权益（equity 表）
- 事件的套利空间（edge_snapshots 表：最优一档上每套的含费边际，单位美元/套）
- 单个结果的市场价格（Polymarket 官方价格历史接口）
"""
from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Iterable, Sequence

from .charts import Candle

BUCKETS = [60, 300, 600, 900, 1800, 3600, 7200, 10800, 14400, 21600, 43200, 86400, 604800]
BUCKET_NAMES = {60: "1分", 300: "5分", 600: "10分", 10800: "3时", 21600: "6时", 900: "15分", 1800: "30分", 3600: "1时", 7200: "2时",
                14400: "4时", 43200: "12时", 86400: "日", 604800: "周"}


def auto_bucket(span_sec: float, max_candles: int, min_bucket: int = 60) -> int:
    """挑一个周期，让蜡烛数不超过 max_candles。"""
    for b in BUCKETS:
        if b >= min_bucket and span_sec / b <= max_candles:
            return b
    return BUCKETS[-1]


def to_ohlc(points: Iterable[tuple[float, float]], bucket: int) -> list[Candle]:
    """points：(时间戳, 值)，可以乱序。空的时段不补蜡烛。"""
    out: list[Candle] = []
    cur_key = None
    o = h = lo = c = 0.0
    n = 0
    for ts, v in sorted(points):
        if v is None:
            continue
        key = int(ts // bucket) * bucket
        if key != cur_key:
            if cur_key is not None:
                out.append(Candle(cur_key, o, h, lo, c, n))
            cur_key, o, h, lo, c, n = key, v, v, v, v, 0
        h, lo, c = max(h, v), min(lo, v), v
        n += 1
    if cur_key is not None:
        out.append(Candle(cur_key, o, h, lo, c, n))
    return out


def chain_opens(candles: Sequence[Candle]) -> list[Candle]:
    """让每根蜡烛的开盘价接上一根的收盘价（权益这类连续量更直观，不会出现跳空的“孤立横线”）。"""
    out: list[Candle] = []
    for i, c in enumerate(candles):
        if i == 0:
            out.append(c)
            continue
        o = out[-1].close
        out.append(Candle(c.ts, o, max(c.high, o), min(c.low, o), c.close, c.n))
    return out


def candles_for(points: list[tuple[float, float]], max_candles: int, bucket: int | None = None,
                chain: bool = True, min_bucket: int = 60) -> tuple[list[Candle], int]:
    if not points:
        return [], bucket or min_bucket
    span = points[-1][0] - points[0][0]
    b = bucket or auto_bucket(span, max_candles, min_bucket)
    cs = to_ohlc(points, b)
    return (chain_opens(cs) if chain else cs), b


# ---------------------------------------------------------------- 数据库读取（只读）
def ro_connect(path: Path) -> sqlite3.Connection:
    """只读打开，不会和正在运行的扫描程序抢写锁。"""
    return sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=10, check_same_thread=False)


def equity_points(db: sqlite3.Connection, mode: str, since: float = 0) -> list[tuple[float, float]]:
    from .portfolio import VALID_EQUITY
    try:
        return db.execute(f"SELECT ts, equity FROM equity WHERE mode=? AND ts>=? AND {VALID_EQUITY} ORDER BY ts",
                          (mode, since)).fetchall()
    except sqlite3.OperationalError:
        return []


def edge_points(db: sqlite3.Connection, event_id: str, which: str = "a1",
                since: float = 0) -> list[tuple[float, float]]:
    col = "a1_unit_edge" if which == "a1" else "a3_unit_edge"
    try:
        return [(t, v) for t, v in db.execute(
            f"SELECT ts, {col} FROM edge_snapshots WHERE event_id=? AND ts>=? AND {col} IS NOT NULL ORDER BY ts",
            (event_id, since)).fetchall()]
    except sqlite3.OperationalError:
        return []


def opportunity_times(db: sqlite3.Connection, event_id: str | None = None, since: float = 0) -> list[float]:
    q = "SELECT ts FROM opportunities WHERE ts>=?"
    args: list = [since]
    if event_id:
        q += " AND event_id=?"
        args.append(event_id)
    try:
        return [r[0] for r in db.execute(q, args).fetchall()]
    except sqlite3.OperationalError:
        return []


def radar(db: sqlite3.Connection, limit: int = 60) -> list[dict]:
    """每个事件最近一次快照 + 近 24 小时最好的一次，按离套利最近排序。"""
    try:
        latest = db.execute("SELECT MAX(ts) FROM edge_snapshots").fetchone()[0]
    except sqlite3.OperationalError:
        return []
    if not latest:
        return []
    rows = db.execute(
        """SELECT s.event_id, s.slug, s.n_legs, s.a1_unit_edge, s.a3_unit_edge, b.best_a1, b.best_a3, b.n
           FROM edge_snapshots s
           JOIN (SELECT event_id, MAX(a1_unit_edge) best_a1, MAX(a3_unit_edge) best_a3, COUNT(*) n, MAX(ts) mts
                 FROM edge_snapshots WHERE ts >= ? GROUP BY event_id) b
             ON b.event_id = s.event_id AND b.mts = s.ts
           ORDER BY MAX(COALESCE(s.a1_unit_edge, -9), COALESCE(s.a3_unit_edge, -9)) DESC LIMIT ?""",
        (latest - 86400, limit)).fetchall()
    titles = dict(db.execute("SELECT event_id, title FROM opportunities GROUP BY event_id").fetchall())
    opp_n = dict(db.execute("SELECT event_id, COUNT(*) FROM opportunities WHERE ts>=? GROUP BY event_id",
                            (latest - 86400,)).fetchall())
    out = []
    for eid, slug, n, a1, a3, b1, b3, cnt in rows:
        out.append({"event_id": eid, "slug": slug, "title": titles.get(eid) or slug.replace("-", " "),
                    "n_legs": n, "a1": a1, "a3": a3, "best_a1": b1, "best_a3": b3, "snapshots": cnt,
                    "opps": opp_n.get(eid, 0)})
    return out


# ---------------------------------------------------------------- 市场价格（网络）
RANGES = {  # 名称: (官方接口 interval, 取样间隔秒)
    "1天": ("1d", 60),
    "1周": ("1w", 600),
    "1月": ("1m", 3600),
    "全部": ("max", 21600),
}


def price_points(token: str, range_name: str = "1周", client=None) -> list[tuple[float, float]]:
    from polymarket import PublicClient
    interval, fidelity = RANGES[range_name]
    import time as _t
    cl = client or PublicClient()
    for attempt in range(3):   # 网络偶尔断开，重试几次
        try:
            pts: list[tuple[float, float]] = []
            for page in cl.list_price_history(asset_id=token, interval=interval, bucket_seconds=fidelity):
                pts.extend((p.timestamp.timestamp(), float(p.price)) for p in page.items)
            return pts
        except Exception:  # noqa: BLE001
            if attempt == 2:
                raise
            _t.sleep(1.5 * (attempt + 1))
    return []
