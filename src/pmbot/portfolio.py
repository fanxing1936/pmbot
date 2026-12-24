"""持仓与资金账本（SQLite）。模拟盘和实盘共用一套表，用 mode 字段区分。

一条 position = 一次策略执行产生的一组腿（整套 / 残留 / 组合）。
状态：open（持有中）→ closed（主动卖出）/ settled（结算兑付）；
     rolled_back（执行失败已回滚）；residual 类型表示回滚没清干净的残留腿。
"""
from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS positions (
  id INTEGER PRIMARY KEY, mode TEXT, strategy TEXT, event_id TEXT, slug TEXT, title TEXT,
  legs_json TEXT, shares REAL, cost REAL, expected_payout REAL,
  status TEXT, opened_ts REAL, closed_ts REAL, proceeds REAL, pnl REAL, exit_reason TEXT,
  meta_json TEXT
);
CREATE TABLE IF NOT EXISTS executions (
  id INTEGER PRIMARY KEY, ts REAL, mode TEXT, strategy TEXT, event_id TEXT,
  ok INTEGER, rolled_back INTEGER, rollback_loss REAL, detail TEXT
);
CREATE TABLE IF NOT EXISTS cash_ledger (
  id INTEGER PRIMARY KEY, ts REAL, mode TEXT, amount REAL, reason TEXT, position_id INTEGER
);
CREATE TABLE IF NOT EXISTS equity (
  ts REAL, mode TEXT, cash REAL, open_cost REAL, mtm REAL, equity REAL
);
CREATE TABLE IF NOT EXISTS capital (
  ts REAL, mode TEXT, bankroll REAL
);
CREATE INDEX IF NOT EXISTS ix_pos_status ON positions(mode, status);
"""


# 旧版本断网时会把全部持仓估成 0，写进了假的权益点（数据保留，读取时跳过）
VALID_EQUITY = "NOT (mtm<=0 AND open_cost>50)"


def load_equity(db: sqlite3.Connection, mode: str, since: float = 0) -> list[tuple[float, float]]:
    """资金曲线，统一换算到当前本金。

    改过本金的话，旧的点要加上之后追加（或减去抽走）的钱，否则加本金会被看成盈利，历史会被看成大回撤。
    """
    pts = db.execute(f"SELECT ts, equity FROM equity WHERE mode=? AND ts>=? AND {VALID_EQUITY} ORDER BY ts",
                     (mode, since)).fetchall()
    try:
        caps = db.execute("SELECT ts, bankroll FROM capital WHERE mode=? ORDER BY ts", (mode,)).fetchall()
    except sqlite3.OperationalError:   # 旧库还没有这张表
        caps = []
    if len(caps) < 2:
        return pts
    now, out, i = caps[-1][1], [], 0
    for ts, eq in pts:
        while i + 1 < len(caps) and caps[i + 1][0] <= ts:
            i += 1
        out.append((ts, eq + now - caps[i][1]))
    return out


@dataclass
class PosLeg:
    token: str
    name: str
    shares: float
    avg_price: float
    condition_id: str = ""
    market_id: str = ""


@dataclass
class Position:
    id: int
    mode: str
    strategy: str
    event_id: str
    slug: str
    title: str
    legs: list[PosLeg]
    shares: float
    cost: float
    expected_payout: float
    status: str
    opened_ts: float
    meta: dict = field(default_factory=dict)


class Portfolio:
    def __init__(self, path: Path, mode: str, bankroll: float):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False, timeout=30)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        self.mode = mode
        self.bankroll = bankroll
        self._note_bankroll()

    def _note_bankroll(self) -> None:
        """本金变了就记一笔（追加 / 抽走资金），盈亏和回撤才不会算错。"""
        last = self.db.execute("SELECT bankroll FROM capital WHERE mode=? ORDER BY ts DESC LIMIT 1",
                               (self.mode,)).fetchone()
        if last is None:
            # 第一次记录：旧库里已有资金曲线的话，从最近一个点反推当时的本金
            r = self.db.execute("SELECT ts, cash FROM equity WHERE mode=? ORDER BY ts DESC LIMIT 1",
                                (self.mode,)).fetchone()
            old = self.bankroll if r is None else round(r[1] - self.db.execute(
                "SELECT COALESCE(SUM(amount),0) FROM cash_ledger WHERE mode=? AND ts<=?",
                (self.mode, r[0])).fetchone()[0], 2)
            self.db.execute("INSERT INTO capital VALUES(0,?,?)", (self.mode, old))
            last = (old,)
        if abs(last[0] - self.bankroll) > 0.01:
            self.db.execute("INSERT INTO capital VALUES(?,?,?)", (time.time(), self.mode, self.bankroll))
        self.db.commit()

    # ---------- 写入 ----------
    def open_position(self, *, strategy: str, event_id: str, slug: str, title: str, legs: list[PosLeg],
                      shares: float, cost: float, expected_payout: float, meta: dict | None = None,
                      status: str = "open") -> int:
        now = time.time()
        cur = self.db.execute(
            "INSERT INTO positions(mode,strategy,event_id,slug,title,legs_json,shares,cost,expected_payout,status,"
            "opened_ts,meta_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (self.mode, strategy, event_id, slug, title, json.dumps([l.__dict__ for l in legs], ensure_ascii=False),
             shares, cost, expected_payout, status, now, json.dumps(meta or {}, ensure_ascii=False)))
        pid = cur.lastrowid
        self._cash(-cost, f"开仓 {strategy}", pid)
        self.db.commit()
        return pid

    def close_position(self, pid: int, *, proceeds: float, status: str, reason: str) -> float:
        row = self.db.execute("SELECT cost FROM positions WHERE id=?", (pid,)).fetchone()
        pnl = proceeds - row[0]
        self.db.execute("UPDATE positions SET status=?, closed_ts=?, proceeds=?, pnl=?, exit_reason=? WHERE id=?",
                        (status, time.time(), proceeds, pnl, reason, pid))
        self._cash(proceeds, f"平仓：{reason}", pid)
        self.db.commit()
        return pnl

    def record_execution(self, *, strategy: str, event_id: str, ok: bool, rolled_back: bool,
                         rollback_loss: float = 0.0, detail: str = "") -> None:
        self.db.execute(
            "INSERT INTO executions(ts,mode,strategy,event_id,ok,rolled_back,rollback_loss,detail) VALUES(?,?,?,?,?,?,?,?)",
            (time.time(), self.mode, strategy, event_id, int(ok), int(rolled_back), rollback_loss, detail))
        self.db.commit()

    def _cash(self, amount: float, reason: str, pid: int | None) -> None:
        self.db.execute("INSERT INTO cash_ledger(ts,mode,amount,reason,position_id) VALUES(?,?,?,?,?)",
                        (time.time(), self.mode, amount, reason, pid))

    # ---------- 查询 ----------
    def open_positions(self, strategy: str | None = None) -> list[Position]:
        q = "SELECT id,mode,strategy,event_id,slug,title,legs_json,shares,cost,expected_payout,status,opened_ts,meta_json " \
            "FROM positions WHERE mode=? AND status='open'"
        args: list = [self.mode]
        if strategy:
            q += " AND strategy=?"
            args.append(strategy)
        out = []
        for r in self.db.execute(q, args).fetchall():
            out.append(Position(r[0], r[1], r[2], r[3], r[4], r[5], [PosLeg(**l) for l in json.loads(r[6])],
                                r[7], r[8], r[9], r[10], r[11], json.loads(r[12] or "{}")))
        return out

    def cash(self) -> float:
        s = self.db.execute("SELECT COALESCE(SUM(amount),0) FROM cash_ledger WHERE mode=?", (self.mode,)).fetchone()[0]
        return self.bankroll + s

    def exposure(self, event_id: str | None = None, strategy_prefix: str | None = None) -> float:
        q = "SELECT COALESCE(SUM(cost),0) FROM positions WHERE mode=? AND status='open'"
        args: list = [self.mode]
        if event_id:
            q += " AND event_id=?"
            args.append(event_id)
        if strategy_prefix:
            q += " AND strategy LIKE ?"
            args.append(strategy_prefix + "%")
        return self.db.execute(q, args).fetchone()[0]

    def realized_pnl_today(self) -> float:
        start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        pnl = self.db.execute("SELECT COALESCE(SUM(pnl),0) FROM positions WHERE mode=? AND closed_ts>=?",
                              (self.mode, start)).fetchone()[0]
        rb = self.db.execute("SELECT COALESCE(SUM(rollback_loss),0) FROM executions WHERE mode=? AND ts>=?",
                             (self.mode, start)).fetchone()[0]
        return pnl - rb

    def rollback_rate(self, window: int, since: float = 0.0) -> tuple[float, int]:
        rows = self.db.execute("SELECT rolled_back FROM executions WHERE mode=? AND strategy LIKE 'A%' AND ts>=? "
                               "ORDER BY id DESC LIMIT ?", (self.mode, since, window)).fetchall()
        if not rows:
            return 0.0, 0
        return sum(r[0] for r in rows) / len(rows), len(rows)

    def last_failure_ts(self, event_id: str) -> float:
        """这个事件最近一次下单失败（腿不全 / 第一条腿没买到）的时间。"""
        r = self.db.execute("SELECT MAX(ts) FROM executions WHERE mode=? AND event_id=? AND ok=0",
                            (self.mode, event_id)).fetchone()
        return r[0] or 0.0

    def open_count(self, event_id: str, strategy: str = "A1") -> int:
        r = self.db.execute("SELECT COUNT(*) FROM positions WHERE mode=? AND event_id=? AND strategy=? "
                            "AND status='open'", (self.mode, event_id, strategy)).fetchone()
        return r[0]

    def leg_fail_rate(self, window: int, since: float = 0.0) -> tuple[float, int]:
        """最近若干次 A1 执行里，买到一部分腿后失败（需要回滚）的比例。"""
        rows = self.db.execute("SELECT rolled_back FROM executions WHERE mode=? AND strategy='A1' AND ts>=? "
                               "ORDER BY id DESC LIMIT ?", (self.mode, since, window)).fetchall()
        if not rows:
            return 0.0, 0
        return sum(r[0] for r in rows) / len(rows), len(rows)

    def last_execution_ts(self, event_id: str) -> float:
        r = self.db.execute("SELECT MAX(ts) FROM executions WHERE mode=? AND event_id=?",
                            (self.mode, event_id)).fetchone()
        return r[0] or 0.0

    def summary(self) -> dict:
        r = self.db.execute(
            "SELECT COUNT(*), COALESCE(SUM(pnl),0) FROM positions WHERE mode=? AND status IN ('closed','settled')",
            (self.mode,)).fetchone()
        ex = self.db.execute("SELECT COUNT(*), COALESCE(SUM(rolled_back),0), COALESCE(SUM(rollback_loss),0) "
                             "FROM executions WHERE mode=?", (self.mode,)).fetchone()
        return {
            "mode": self.mode, "bankroll": self.bankroll, "cash": self.cash(), "open_cost": self.exposure(),
            "open_count": len(self.open_positions()), "closed_count": r[0], "realized_pnl": r[1],
            "executions": ex[0], "rollbacks": ex[1], "rollback_loss": ex[2], "pnl_today": self.realized_pnl_today(),
        }

    def recent(self, limit: int = 20) -> list[tuple]:
        return self.db.execute(
            "SELECT id,strategy,status,title,shares,cost,proceeds,pnl,exit_reason,opened_ts,closed_ts FROM positions "
            "WHERE mode=? ORDER BY id DESC LIMIT ?", (self.mode, limit)).fetchall()

    def record_equity(self, mtm: float) -> None:
        """mtm：持仓按当前买一价估算的可变现价值（扣费）。"""
        cash = self.cash()
        self.db.execute("INSERT INTO equity VALUES(?,?,?,?,?,?)",
                        (time.time(), self.mode, cash, self.exposure(), mtm, cash + mtm))
        self.db.commit()

    def equity_curve(self, since: float = 0) -> list[tuple[float, float]]:
        return load_equity(self.db, self.mode, since)

    def reset_paper(self) -> None:
        if self.mode not in ("paper", "shadow"):
            raise RuntimeError("只能重置模拟账本")
        for t in ("positions", "executions", "cash_ledger", "equity", "capital"):
            self.db.execute(f"DELETE FROM {t} WHERE mode=?", (self.mode,))
        self._note_bankroll()
