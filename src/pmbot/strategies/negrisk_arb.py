"""策略 A：negRisk 互斥事件整套套利（只评估，不下单）。

A1 买齐 YES：Σ(YES 卖价 + 费) < 1 → 买一整套，结算时必有且仅有一个兑付 $1（或价格回归后整套卖出止盈）。
A3 铸造卖出：1 pUSD split 出 YES_i + NO_i，NO_i 转换为其余各结果的 YES → 得到整套 YES，成本 $1；
            Σ(YES 买价 − 费) > 1 → 整套卖出，当场离场。
            （A2"买齐 NO"在统一订单簿下与 A3 是同一个信号：NO 卖价 = 1 − YES 买价，费用公式对称，
             区别只在于 A2 要占用约 N−1 美元资金等结算，所以这里只算 A3。）

残余风险（P1 只记录，不消除）：
- 非增强型事件理论上互斥且完备；若所有结果都判 NO，A1 整套归零。
- split/转换的链上费用未计入（官方走 Relayer 免 gas，待实测）。
- 批量盘口不是同一时刻的快照，腿之间可能有几百毫秒的时间差。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone

from ..config import StrategyACfg
from ..data.books import Book
from ..data.gamma import NegRiskEvent
from ..pricing.depth import Leg, walk_set


@dataclass
class Opportunity:
    strategy: str            # "A1" 或 "A3"
    event_id: str
    slug: str
    title: str
    n_legs: int
    shares: float
    capital: float           # 需要投入的资金（A1 含费成本；A3 铸造成本 = 股数 × $1）
    proceeds: float          # A1 结算兑付；A3 扣费卖出收入
    fees: float
    hours_to_end: float | None
    top_sum: float           # 最优一档价格之和（A1 卖一和；A3 买一和）
    legs: list[dict] = field(default_factory=list)

    @property
    def profit(self) -> float:
        return self.proceeds - self.capital

    @property
    def profit_pct(self) -> float:
        return self.profit / self.capital if self.capital > 0 else 0.0

    @property
    def annualized(self) -> float | None:
        """A1 按持有到结算的年化；A3 当场离场，不计年化。"""
        if self.strategy != "A1" or not self.hours_to_end or self.hours_to_end <= 0:
            return None
        return self.profit_pct * (365 * 24 / self.hours_to_end)


def _legs(ev: NegRiskEvent, books: dict[str, Book], side: str) -> list[Leg] | None:
    legs = []
    for o in ev.outcomes:
        b = books.get(o.yes_token)
        if b is None:
            return None
        levels = b.asks if side == "buy" else b.bids
        if not levels:
            return None
        legs.append(Leg(name=o.name, levels=levels, fees=o.fees, min_size=max(o.min_size, b.min_size)))
    return legs


def evaluate_event(ev: NegRiskEvent, books: dict[str, Book], cfg: StrategyACfg,
                   now: datetime | None = None) -> list[Opportunity]:
    if ev.skip_reason or (cfg.exclude_augmented and ev.augmented):
        return []
    now = now or datetime.now(timezone.utc)
    hte = ev.hours_to_end(now)
    if hte is not None and hte < cfg.min_hours_to_end:
        return []

    found: list[Opportunity] = []

    # ---- A1：买齐 YES ----
    if hte is None or hte <= cfg.max_days_to_end * 24:
        legs = _legs(ev, books, "buy")
        if legs:
            fill = walk_set(legs, side="buy", unit_value=1.0, max_notional=cfg.max_usd_per_opp)
            found += _accept("A1", ev, legs, fill, capital=fill.net, proceeds=fill.shares * 1.0,
                             hte=hte, cfg=cfg)

    # ---- A3：铸造整套后卖出 ----
    legs = _legs(ev, books, "sell")
    if legs:
        fill = walk_set(legs, side="sell", unit_value=1.0, max_notional=cfg.max_usd_per_opp)
        found += _accept("A3", ev, legs, fill, capital=fill.shares * 1.0, proceeds=fill.net,
                         hte=hte, cfg=cfg)
    return found


def _accept(kind: str, ev: NegRiskEvent, legs: list[Leg], fill, *, capital: float, proceeds: float,
            hte: float | None, cfg: StrategyACfg) -> list[Opportunity]:
    if fill.shares <= 0:
        return []
    need = max(lg.min_size for lg in legs)
    if fill.shares < need:
        return []
    opp = Opportunity(
        strategy=kind, event_id=ev.event_id, slug=ev.slug, title=ev.title, n_legs=len(legs),
        shares=fill.shares, capital=capital, proceeds=proceeds, fees=fill.fees, hours_to_end=hte,
        top_sum=sum(lg.levels[0][0] for lg in legs), legs=fill.per_leg,
    )
    if opp.profit < cfg.min_profit_usd:
        return []
    # A3 当场离场，收益率门槛同样适用（防止为极薄利润去做链上操作）
    if opp.profit_pct < cfg.min_profit_pct:
        return []
    return [opp]
