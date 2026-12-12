"""SQLite 记账：扫描记录、机会快照、机会"持续期"（episode）、边际差距快照。"""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS scans (
  id INTEGER PRIMARY KEY, ts REAL, duration_ms REAL,
  n_negrisk INTEGER, n_eligible INTEGER, n_augmented INTEGER, n_skipped INTEGER,
  n_books INTEGER, n_opps INTEGER
);
CREATE TABLE IF NOT EXISTS opportunities (
  id INTEGER PRIMARY KEY, scan_id INTEGER, ts REAL, strategy TEXT, event_id TEXT, slug TEXT,
  title TEXT, n_legs INTEGER, shares REAL, capital REAL, proceeds REAL, profit REAL,
  profit_pct REAL, annualized REAL, fees REAL, hours_to_end REAL, top_sum REAL, legs_json TEXT
);
CREATE TABLE IF NOT EXISTS episodes (
  id INTEGER PRIMARY KEY, strategy TEXT, event_id TEXT, slug TEXT, title TEXT,
  first_seen REAL, last_seen REAL, scans_seen INTEGER,
  max_profit REAL, max_profit_pct REAL, max_shares REAL, open INTEGER
);
CREATE TABLE IF NOT EXISTS edge_snapshots (
  ts REAL, event_id TEXT, slug TEXT, n_legs INTEGER,
  a1_unit_edge REAL, a3_unit_edge REAL
);
CREATE INDEX IF NOT EXISTS ix_opp_ts ON opportunities(ts);
CREATE INDEX IF NOT EXISTS ix_ep_open ON episodes(open, strategy, event_id);
"""


class Ledger:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=30, check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")   # 让界面可以同时读取，不阻塞写入
        self.db.executescript(SCHEMA)
        # 上次运行没关闭的 episode 一律关闭（中间断过，持续时间不可信）
        self.db.execute("UPDATE episodes SET open=0 WHERE open=1")
        self.db.commit()

    def record_scan(self, **kw) -> int:
        cols = ",".join(kw)
        cur = self.db.execute(f"INSERT INTO scans({cols}) VALUES({','.join('?' * len(kw))})", list(kw.values()))
        return cur.lastrowid

    def record_opps(self, scan_id: int, ts: float, opps) -> None:
        rows = [(
            scan_id, ts, o.strategy, o.event_id, o.slug, o.title, o.n_legs, o.shares, o.capital,
            o.proceeds, o.profit, o.profit_pct, o.annualized, o.fees, o.hours_to_end, o.top_sum,
            json.dumps(o.legs, ensure_ascii=False),
        ) for o in opps]
        self.db.executemany(
            "INSERT INTO opportunities(scan_id,ts,strategy,event_id,slug,title,n_legs,shares,capital,proceeds,"
            "profit,profit_pct,annualized,fees,hours_to_end,top_sum,legs_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            rows,
        )

    def update_episodes(self, ts: float, opps) -> None:
        """同一 (策略, 事件) 连续出现算一个 episode；某次扫描没出现就关闭。"""
        seen = set()
        for o in opps:
            key = (o.strategy, o.event_id)
            seen.add(key)
            row = self.db.execute(
                "SELECT id,max_profit,max_profit_pct,max_shares FROM episodes WHERE open=1 AND strategy=? AND event_id=?",
                key).fetchone()
            if row:
                self.db.execute(
                    "UPDATE episodes SET last_seen=?, scans_seen=scans_seen+1, max_profit=?, max_profit_pct=?, "
                    "max_shares=? WHERE id=?",
                    (ts, max(row[1], o.profit), max(row[2], o.profit_pct), max(row[3], o.shares), row[0]))
            else:
                self.db.execute(
                    "INSERT INTO episodes(strategy,event_id,slug,title,first_seen,last_seen,scans_seen,max_profit,"
                    "max_profit_pct,max_shares,open) VALUES(?,?,?,?,?,?,1,?,?,?,1)",
                    (o.strategy, o.event_id, o.slug, o.title, ts, ts, o.profit, o.profit_pct, o.shares))
        for eid, strat, ev in self.db.execute("SELECT id,strategy,event_id FROM episodes WHERE open=1").fetchall():
            if (strat, ev) not in seen:
                self.db.execute("UPDATE episodes SET open=0 WHERE id=?", (eid,))

    def record_edges(self, ts: float, rows: list[tuple]) -> None:
        self.db.executemany("INSERT INTO edge_snapshots VALUES(?,?,?,?,?,?)", [(ts, *r) for r in rows])

    def commit(self) -> None:
        self.db.commit()

    def close(self) -> None:
        self.db.commit()
        self.db.close()


def now() -> float:
    return time.time()
