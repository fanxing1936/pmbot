"""Polymarket taker 手续费。

官方公式（2026-11-20 起）：fee = C × feeRate × p × (1 − p)，只有 taker 付费，以 USDC 计。
Gamma 的每个 market 上带有 feeSchedule = {rate, exponent, takerOnly, rebateRate}。
这里按 fee/股 = rate × (p(1−p))^exponent 计算；exponent=1 时与官方公式一致。
exponent≠1 的含义官方文档没有说明，遇到时会记日志提示核实。
返佣（rebate）不计入，保守估计。
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class FeeSchedule:
    rate: float = 0.0
    exponent: float = 1.0
    enabled: bool = True

    @classmethod
    def from_market(cls, m: dict) -> "FeeSchedule":
        if not m.get("feesEnabled", True):
            return cls(rate=0.0, enabled=False)
        fs = m.get("feeSchedule") or {}
        # 没有 feeSchedule 字段时按最高的 0.05 保守估计
        return cls(rate=float(fs.get("rate", 0.05)), exponent=float(fs.get("exponent", 1) or 1))

    def per_share(self, price: float) -> float:
        """在价格 price 吃单 1 股的手续费（USDC）。"""
        if not self.enabled or self.rate <= 0:
            return 0.0
        x = price * (1.0 - price)
        if x <= 0:
            return 0.0
        return self.rate * x**self.exponent

    def fee(self, shares: float, price: float) -> float:
        return shares * self.per_share(price)
