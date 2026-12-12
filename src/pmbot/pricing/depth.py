"""沿多条腿的盘口同步累加，求"整套仍然有利润"的最大股数。

买方向（A1）：每条腿按卖盘从低到高吃，每股整套的边际成本 = Σ(价格 + 手续费)。
            只要边际成本 < 每套兑付（payout），继续吃。
卖方向（A3）：每条腿按买盘从高到低卖，每股整套的边际收入 = Σ(价格 − 手续费)。
            只要边际收入 > 每套成本（unit_cost），继续卖。
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .fees import FeeSchedule

Level = tuple[float, float]  # (price, size)


@dataclass
class Leg:
    name: str
    levels: list[Level]          # 已按"最优在前"排好序
    fees: FeeSchedule
    min_size: float = 0.0


@dataclass
class SetFill:
    buy: bool = True
    shares: float = 0.0
    gross: float = 0.0           # 买：总成本（不含费）；卖：总收入（不含费）
    fees: float = 0.0
    per_leg: list[dict] = field(default_factory=list)

    @property
    def net(self) -> float:
        """买：含费总成本；卖：扣费后净收入。"""
        return self.gross + self.fees if self.buy else self.gross - self.fees


def walk_set(legs: list[Leg], *, side: str, unit_value: float,
             max_shares: float | None = None, max_notional: float | None = None,
             min_edge: float = 0.0) -> SetFill:
    """side='buy'：unit_value 为每套兑付；side='sell'：unit_value 为每套成本。

    min_edge：每股整套至少要有的边际优势（防止吃到刚好打平的档位）。
    max_notional：买方向按含费成本截断，卖方向按 unit_value×股数 截断。
    """
    assert side in ("buy", "sell")
    buy = side == "buy"
    res = SetFill(buy=buy)
    if not legs or any(not lg.levels for lg in legs):
        return res
    idx = [0] * len(legs)
    left = [lg.levels[0][1] for lg in legs]
    legs_acc = [{"name": lg.name, "shares": 0.0, "gross": 0.0, "fees": 0.0, "worst_price": None} for lg in legs]

    while True:
        prices = [lg.levels[idx[i]][0] for i, lg in enumerate(legs)]
        unit_fee = sum(lg.fees.per_share(p) for lg, p in zip(legs, prices))
        if buy:
            unit_net = sum(prices) + unit_fee
            edge = unit_value - unit_net
        else:
            unit_net = sum(prices) - unit_fee
            edge = unit_net - unit_value
        if edge <= min_edge:
            break
        step = min(left)
        if max_shares is not None:
            step = min(step, max_shares - res.shares)
        if max_notional is not None:
            per_share_notional = unit_net if buy else unit_value
            step = min(step, (max_notional - (res.net if buy else res.shares * unit_value)) / per_share_notional)
        if step <= 1e-9:
            break
        res.shares += step
        res.gross += step * sum(prices)
        res.fees += step * unit_fee
        exhausted = False
        for i, lg in enumerate(legs):
            acc = legs_acc[i]
            acc["shares"] += step
            acc["gross"] += step * prices[i]
            acc["fees"] += step * lg.fees.per_share(prices[i])
            acc["worst_price"] = prices[i]
            left[i] -= step
            if left[i] <= 1e-9:
                idx[i] += 1
                if idx[i] >= len(lg.levels):
                    exhausted = True          # 先把所有腿记完账，再退出
                else:
                    left[i] = lg.levels[idx[i]][1]
        if exhausted:
            break
    res.per_leg = legs_acc
    return res
