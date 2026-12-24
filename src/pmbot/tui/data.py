"""界面用的只读查询。界面只读数据库，交易全部由后台引擎负责，两者互不干扰。"""
from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

from ..config import Settings
from ..kline import ro_connect


@dataclass
class AccountView:
    mode: str
    bankroll: float
    cash: float = 0.0
    equity: float = 0.0
    settle_equity: float = 0.0
    open_cost: float = 0.0
    open_count: int = 0
    realized: float = 0.0
    executions: int = 0
    rollbacks: int = 0
    max_dd: float = 0.0
    points: list | None = None

    @property
    def ret(self) -> float:
        return self.equity / self.bankroll - 1 if self.bankroll else 0.0

    @property
    def settle_ret(self) -> float:
        return self.settle_equity / self.bankroll - 1 if self.bankroll else 0.0


class Reader:
    def __init__(self, cfg: Settings):
        self.cfg = cfg
        self._db: sqlite3.Connection | None = None

    @property
    def db(self) -> sqlite3.Connection | None:
        if self._db is None and Path(self.cfg.db_path).exists():
            self._db = ro_connect(self.cfg.db_path)
        return self._db

    def bankroll(self, mode: str) -> float:
        return self.cfg.scan.shadow_bankroll_usd if mode == "shadow" else self.cfg.bankroll_usd

    def _q(self, sql: str, args=(), one: bool = False):
        if self.db is None:
            return None if one else []
        try:
            cur = self.db.execute(sql, args)
            return cur.fetchone() if one else cur.fetchall()
        except sqlite3.OperationalError:
            return None if one else []

    def account(self, mode: str) -> AccountView:
        bank = self.bankroll(mode)
        v = AccountView(mode, bank, cash=bank, equity=bank, settle_equity=bank)
        r = self._q("SELECT COALESCE(SUM(amount),0) FROM cash_ledger WHERE mode=?", (mode,), one=True)
        v.cash = bank + (r[0] if r else 0)
        r = self._q("SELECT COUNT(*), COALESCE(SUM(cost),0), "
                    "COALESCE(SUM(CASE WHEN strategy='A1' THEN expected_payout ELSE cost END),0) "
                    "FROM positions WHERE mode=? AND status='open'", (mode,), one=True)
        if r:
            v.open_count, v.open_cost = r[0], r[1]
            v.settle_equity = v.cash + r[2]
        r = self._q("SELECT COALESCE(SUM(pnl),0) FROM positions WHERE mode=? AND status IN ('closed','settled')",
                    (mode,), one=True)
        rb = self._q("SELECT COUNT(*), COALESCE(SUM(rolled_back),0), COALESCE(SUM(rollback_loss),0) "
                     "FROM executions WHERE mode=?", (mode,), one=True)
        v.realized = (r[0] if r else 0) - (rb[2] if rb else 0)
        if rb:
            v.executions, v.rollbacks = rb[0], rb[1]
        from ..portfolio import VALID_EQUITY
        pts = self._q(f"SELECT ts, equity FROM equity WHERE mode=? AND {VALID_EQUITY} ORDER BY ts", (mode,))
        v.points = pts
        if pts:
            v.equity = pts[-1][1]
            peak = bank
            for _, e in pts:
                peak = max(peak, e)
                v.max_dd = max(v.max_dd, (peak - e) / peak if peak else 0)
        else:
            v.equity = v.cash + v.open_cost
        return v

    def positions(self, mode: str, limit: int = 30) -> list[tuple]:
        return self._q("SELECT id,strategy,status,title,shares,cost,expected_payout,proceeds,pnl,opened_ts "
                       "FROM positions WHERE mode=? ORDER BY (status='open') DESC, id DESC LIMIT ?", (mode, limit))

    def trade_times(self, mode: str) -> tuple[list[float], list[float]]:
        """开仓时间、平仓/结算时间（画 K 线上的 ▲ ▼）。"""
        buys = [r[0] for r in self._q("SELECT opened_ts FROM positions WHERE mode=? AND status!='rolled_back'",
                                      (mode,))]
        sells = [r[0] for r in self._q("SELECT closed_ts FROM positions WHERE mode=? AND closed_ts IS NOT NULL "
                                       "AND status IN ('closed','settled')", (mode,))]
        return buys, sells

    def recent_opps(self, limit: int = 30) -> list[tuple]:
        return self._q("SELECT ts,strategy,title,n_legs,capital,profit,profit_pct,annualized FROM opportunities "
                       "ORDER BY id DESC LIMIT ?", (limit,))

    def scan_stats(self, hours: float = 24) -> dict:
        since = time.time() - hours * 3600
        r = self._q("SELECT COUNT(*), MAX(ts), AVG(duration_ms), MAX(n_eligible) FROM scans WHERE ts>=?",
                    (since,), one=True) or (0, None, None, None)
        o = self._q("SELECT COUNT(*), COUNT(DISTINCT event_id) FROM opportunities WHERE ts>=?", (since,),
                    one=True) or (0, 0)
        return {"scans": r[0], "last": r[1], "avg_ms": r[2] or 0, "eligible": r[3] or 0,
                "opps": o[0], "opp_events": o[1]}

    def close(self) -> None:
        if self._db is not None:
            self._db.close()
            self._db = None
