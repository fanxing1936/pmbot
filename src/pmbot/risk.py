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


def yield_hurdle(cfg: Settings, pf: Portfolio) -> float:
    """当前的年化门槛。钱多时 15% 就值得做；钱快用满时，低收益的仓位会挤掉后面更好的机会，门槛要更高。"""
    lo, hi = cfg.strategy_a.min_annualized, cfg.strategy_a.min_annualized_full
    limit = cfg.risk.max_total_exposure_pct * pf.bankroll
    used = pf.exposure() / limit if limit > 0 else 1.0
    return lo + max(0.0, hi - lo) * max(0.0, min(1.0, (used - 0.5) / 0.5))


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
            # 只看最近一段时间：否则熔断后不再有新执行，回滚率永远降不下来，账户会被永久锁住
            rate, n = self.pf.rollback_rate(r.rollback_window, since=time.time() - r.rollback_window_sec)
            if n >= 5 and rate > r.rollback_rate_stop:
                return RiskDecision(False, f"最近 {n} 次执行回滚率 {rate:.0%} 超过上限")

        now = time.time()
        if now - self.pf.last_execution_ts(event_id) < r.event_cooldown_sec:
            return RiskDecision(False, "事件冷却中")
        if strategy.startswith("A") and now - self.pf.last_failure_ts(event_id) < r.fail_cooldown_sec:
            return RiskDecision(False, f"这个事件 {r.fail_cooldown_sec / 3600:.0f} 小时内下单失败过，暂不再碰")
        if strategy == "A1" and self.pf.open_count(event_id, "A1") >= r.max_open_per_event:
            return RiskDecision(False, f"这个事件已持有 {r.max_open_per_event} 笔，不再加仓")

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
