"""历史/实时观测数据库 + 加权校准。

数据来源（source 字段）：
- github ：Jon-Becker/prediction-market-analysis 数据集（预积累，权重 = history.weight）
- api    ：官方历史价格接口抓取的已结算市场（预积累，权重 = history.weight）
- live   ：本程序运行时自己记录的价格，等市场结算后回填结果（主动积累，权重 = 1）

用途：
1. 价格校准：某个价格区间的合约，最后真实兑现的比例是多少（组合策略用来修正单腿概率）
2. negRisk "全部判 NO" 的频率（A1 整套归零的残余风险）
"""
from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS price_obs (
  source TEXT, market_key TEXT, token TEXT, ts REAL, price REAL, outcome REAL,
  PRIMARY KEY (source, market_key, token, ts)
);
CREATE TABLE IF NOT EXISTS negrisk_outcomes (
  source TEXT, event_id TEXT PRIMARY KEY, n_outcomes INTEGER, all_no INTEGER, ts REAL
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE INDEX IF NOT EXISTS ix_obs_pending ON price_obs(source, outcome);
"""

HIST_SOURCES = ("github", "api")
BUCKET = 0.05


class HistoryStore:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False, timeout=30)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)

    def add_obs(self, rows: list[tuple]) -> None:
        """rows: (source, market_key, token, ts, price, outcome 或 None)"""
        self.db.executemany("INSERT OR IGNORE INTO price_obs VALUES(?,?,?,?,?,?)", rows)
        self.db.commit()

    def pending_live_markets(self, limit: int = 200) -> list[str]:
        return [r[0] for r in self.db.execute(
            "SELECT DISTINCT market_key FROM price_obs WHERE source='live' AND outcome IS NULL LIMIT ?", (limit,))]

    def set_outcome(self, source: str, market_key: str, outcome: float) -> None:
        self.db.execute("UPDATE price_obs SET outcome=? WHERE source=? AND market_key=? AND outcome IS NULL",
                        (outcome, source, market_key))
        self.db.commit()

    def last_obs_ts(self, source: str, market_key: str) -> float:
        r = self.db.execute("SELECT MAX(ts) FROM price_obs WHERE source=? AND market_key=?",
                            (source, market_key)).fetchone()
        return r[0] or 0.0

    def add_negrisk_outcome(self, source: str, event_id: str, n: int, all_no: bool) -> None:
        self.db.execute("INSERT OR REPLACE INTO negrisk_outcomes VALUES(?,?,?,?,?)",
                        (source, event_id, n, int(all_no), time.time()))
        self.db.commit()

    def set_meta(self, k: str, v: str) -> None:
        self.db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (k, v))
        self.db.commit()

    def get_meta(self, k: str) -> str | None:
        r = self.db.execute("SELECT value FROM meta WHERE key=?", (k,)).fetchone()
        return r[0] if r else None

    def counts(self) -> dict:
        out = {}
        for src, n, resolved in self.db.execute(
                "SELECT source, COUNT(*), SUM(outcome IS NOT NULL) FROM price_obs GROUP BY source"):
            out[src] = {"obs": n, "resolved": resolved or 0}
        for src, n, alln in self.db.execute(
                "SELECT source, COUNT(*), SUM(all_no) FROM negrisk_outcomes GROUP BY source"):
            out.setdefault(src, {}).update({"negrisk_events": n, "all_no": alln or 0})
        return out


@dataclass
class Bucket:
    lo: float
    w_n: float = 0.0       # 加权样本数
    w_yes: float = 0.0     # 加权兑现数
    n_hist: int = 0
    n_live: int = 0

    @property
    def mid(self) -> float:
        return self.lo + BUCKET / 2


class Calibrator:
    """按 5% 价格区间统计真实兑现率。历史样本权重 = weight（<1），实时样本权重 = 1。

    估计值向市场价格收缩：p̂ = (Σw·y + k·price) / (Σw + k)，样本少时基本等于市场价。
    """

    def __init__(self, store: HistoryStore, weight: float, prior_strength: float = 50.0):
        self.weight = weight
        self.k = prior_strength
        self.buckets = [Bucket(i * BUCKET) for i in range(int(1 / BUCKET))]
        q = "SELECT source, price, outcome FROM price_obs WHERE outcome IS NOT NULL AND price > 0 AND price < 1"
        for src, price, outcome in store.db.execute(q):
            b = self.buckets[min(len(self.buckets) - 1, int(price / BUCKET))]
            w = 1.0 if src == "live" else weight
            b.w_n += w
            b.w_yes += w * outcome
            if src == "live":
                b.n_live += 1
            else:
                b.n_hist += 1

    def prob(self, price: float) -> float:
        b = self.buckets[min(len(self.buckets) - 1, max(0, int(price / BUCKET)))]
        return (b.w_yes + self.k * price) / (b.w_n + self.k)

    def table(self) -> list[tuple]:
        """(区间, 历史样本, 实时样本, 加权兑现率, 历史有效占比)"""
        rows = []
        for b in self.buckets:
            if b.w_n <= 0:
                continue
            hist_eff = b.n_hist * self.weight
            rows.append((f"{b.lo:.2f}-{b.lo + BUCKET:.2f}", b.n_hist, b.n_live, b.w_yes / b.w_n,
                         hist_eff / b.w_n if b.w_n else 0))
        return rows
