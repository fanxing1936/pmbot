"""风控：所有开仓前的最后一道关卡。返回是否允许，以及允许的最大投入。"""
from __future__ import annotations

import time
from dataclasses import dataclass

from .config import Settings
from .portfolio import Portfolio


@dataclass
class RiskDecision:
    ok: bool
    reason: str = ""
    max_capital: float = 0.0


class RiskManager:
    def __init__(self, cfg: Settings, portfolio: Portfolio):
        self.cfg = cfg
        self.pf = portfolio

    def halted(self) -> str | None:
        """全局停机原因；None 表示可以开仓。"""
        if self.cfg.kill_switch.exists():
            return f"紧急停止文件 {self.cfg.kill_switch.name} 存在"
        limit = -self.cfg.risk.daily_loss_stop_pct * self.pf.bankroll
        if self.pf.realized_pnl_today() <= limit:
            return f"当日亏损触及熔断线 ${-limit:.2f}"
        return None

    def check(self, *, strategy: str, event_id: str, capital: float) -> RiskDecision:
        h = self.halted()
        if h:
            return RiskDecision(False, h)
        r = self.cfg.risk
        bank = self.pf.bankroll

        if strategy.startswith("A"):
            rate, n = self.pf.rollback_rate(r.rollback_window)
            if n >= 5 and rate > r.rollback_rate_stop:
                return RiskDecision(False, f"最近 {n} 次执行回滚率 {rate:.0%} 超过上限")

        if time.time() - self.pf.last_execution_ts(event_id) < r.event_cooldown_sec:
            return RiskDecision(False, "事件冷却中")

        room = [
            ("单事件敞口", r.max_event_exposure_pct * bank - self.pf.exposure(event_id=event_id)),
            ("总敞口", r.max_total_exposure_pct * bank - self.pf.exposure()),
            ("可用现金", self.pf.cash()),
        ]
        if strategy == "COMBO":
            room.append(("组合预算", self.cfg.combos.budget_pct * bank - self.pf.exposure(strategy_prefix="COMBO")))
            room.append(("单笔组合上限", self.cfg.combos.max_usd_per_combo))
        else:
            room.append(("单笔上限", self.cfg.strategy_a.max_usd_per_opp))
        name, m = min(room, key=lambda x: x[1])
        if m <= 0:
            return RiskDecision(False, f"{name}已用完")
        return RiskDecision(True, "" if m >= capital else f"受{name}限制缩量", min(m, capital))
