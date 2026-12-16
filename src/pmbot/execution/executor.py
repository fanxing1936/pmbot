"""策略 A 的执行：多腿下单、失败回滚、记账。模拟盘和实盘共用。"""
from __future__ import annotations

import logging
import math
from dataclasses import dataclass

from ..config import Settings
from ..data.gamma import NegRiskEvent
from ..portfolio import Portfolio, PosLeg
from ..strategies.negrisk_arb import Opportunity
from .traders import Fill, OrderReq, Trader

log = logging.getLogger(__name__)


@dataclass
class ExecResult:
    ok: bool
    message: str
    position_id: int | None = None
    pnl: float = 0.0


def _floor2(x: float) -> float:
    return math.floor(x * 100 + 1e-9) / 100


def hardest_leg(orders: list[OrderReq], books: dict) -> int:
    """最难成交的腿：限价内可吃的挂单量 / 需要的股数 最小的那条（没有盘口信息时取第一条）。"""
    best, best_slack = 0, float("inf")
    for i, o in enumerate(orders):
        b = books.get(o.token)
        if b is None:
            continue
        avail = sum(s for p, s in b.asks if p <= o.price + 1e-12)
        slack = avail / o.shares if o.shares > 0 else float("inf")
        if slack < best_slack:
            best, best_slack = i, slack
    return best


class Executor:
    def __init__(self, cfg: Settings, trader: Trader, portfolio: Portfolio):
        self.cfg = cfg
        self.trader = trader
        self.pf = portfolio

    # ------------------------------------------------------------------ A1
    def execute_a1(self, ev: NegRiskEvent, opp: Opportunity, max_capital: float,
                   books: dict | None = None) -> ExecResult:
        scale = min(1.0, max_capital / opp.capital) if opp.capital > 0 else 0
        shares = _floor2(opp.shares * scale)
        min_size = max(o.min_size for o in ev.outcomes)
        if shares < min_size:
            return ExecResult(False, f"缩量后 {shares} 股低于最小下单量 {min_size}")
        orders = []
        for o, leg in zip(ev.outcomes, opp.legs):
            px = min(0.999, leg["worst_price"] + self.cfg.execution.slippage_ticks * o.tick)
            orders.append(OrderReq(o.yes_token, "BUY", round(px, 6), shares, o.fees, "FOK"))

        # 先单独买最难成交的那条腿：买不到就什么都不买，不会留下残留腿
        first = hardest_leg(orders, books or {})
        f0 = self.trader.post_batch([orders[first]])[0]
        if not f0.ok:
            self.pf.record_execution(strategy="A1", event_id=ev.event_id, ok=False, rolled_back=False,
                                     detail=f"最难的一条腿 {ev.outcomes[first].name} 没买到，未开仓")
            self.pf.db.commit()
            return ExecResult(False, f"最难成交的腿（{ev.outcomes[first].name[:30]}）没买到，没有开仓，无损失")
        rest = [i for i in range(len(orders)) if i != first]
        rest_fills = self.trader.post_batch([orders[i] for i in rest]) if rest else []
        fills: list[Fill] = [f0] * len(orders)
        for i, f in zip(rest, rest_fills):
            fills[i] = f

        if all(f.ok for f in fills):
            cost = sum(f.notional + f.fee for f in fills)
            legs = [PosLeg(o.yes_token, o.name, f.shares, f.avg_price, o.condition_id, o.market_id)
                    for o, f in zip(ev.outcomes, fills)]
            pid = self.pf.open_position(
                strategy="A1", event_id=ev.event_id, slug=ev.slug, title=ev.title, legs=legs, shares=shares,
                cost=cost, expected_payout=shares * 1.0,
                meta={"neg_risk_market_id": ev.neg_risk_market_id, "planned_profit": opp.profit * scale})
            self.pf.record_execution(strategy="A1", event_id=ev.event_id, ok=True, rolled_back=False)
            return ExecResult(True, f"A1 买齐 {len(fills)} 条腿 × {shares} 股，成本 ${cost:.2f}，"
                                    f"结算兑付 ${shares:.2f}", pid, shares - cost)

        loss, residual_cost = self._rollback(ev, fills, [o.yes_token for o in ev.outcomes], strategy="A1")
        bad = [o.name for o, f in zip(ev.outcomes, fills) if not f.ok]
        tail = f"；残留腿成本 ${residual_cost:.2f} 交给离场模块（先尝试补齐缺腿）" if residual_cost > 0 else ""
        return ExecResult(False, f"A1 腿不全（失败：{', '.join(bad)[:80]}），已卖回部分亏 ${loss:.2f}{tail}")

    def _rollback(self, ev: NegRiskEvent, fills: list[Fill], tokens: list[str],
                  strategy: str) -> tuple[float, float]:
        """把已成交的腿卖掉。卖不掉的部分转成 RESIDUAL 持仓交给离场模块处理。"""
        floor_pct = 1 - self.cfg.execution.rollback_max_loss_pct
        reqs, idx = [], []
        for i, (o, f) in enumerate(zip(ev.outcomes, fills)):
            if f.ok and f.shares > 0:
                reqs.append(OrderReq(tokens[i], "SELL", max(o.tick, round(f.avg_price * floor_pct, 4)),
                                     _floor2(f.shares), o.fees, "FAK"))
                idx.append(i)
        loss = 0.0
        residual: list[PosLeg] = []
        residual_cost = 0.0
        if reqs:
            sells = self.trader.post_batch(reqs)
            for r, i, s in zip(reqs, idx, sells):
                f = fills[i]
                o = ev.outcomes[i]
                basis = f.notional + f.fee
                sold = s.shares if s.ok else 0.0
                proceeds = (s.notional - s.fee) if s.ok else 0.0
                part_basis = basis * (sold / f.shares) if f.shares else 0.0
                loss += part_basis - proceeds
                left = f.shares - sold
                if left > 1e-6:
                    residual.append(PosLeg(r.token, o.name, left, f.avg_price, o.condition_id, o.market_id))
                    residual_cost += basis - part_basis
        if residual:
            have = {l.token for l in residual}
            missing = [{"token": o.yes_token, "name": o.name, "condition_id": o.condition_id,
                        "market_id": o.market_id, "tick": o.tick, "min_size": o.min_size,
                        "fee_rate": getattr(o.fees, "rate", 0.0)}
                       for o in ev.outcomes if o.yes_token not in have] if strategy == "A1" else []
            self.pf.open_position(strategy="RESIDUAL", event_id=ev.event_id, slug=ev.slug, title=ev.title,
                                  legs=residual, shares=0, cost=residual_cost, expected_payout=0,
                                  meta={"from": strategy, "missing": missing})
            # open_position 扣了现金；这部分成本本来已经花掉了，补回来避免重复扣
            self.pf._cash(residual_cost, "残留仓位成本结转", None)
            self.pf.db.commit()
        self.pf.record_execution(strategy=strategy, event_id=ev.event_id, ok=False, rolled_back=True,
                                 rollback_loss=max(0.0, loss),
                                 detail=f"残留腿 {len(residual)} 条" if residual else "")
        # 回滚的买入花费和卖出收入都要记现金
        spent = sum(f.notional + f.fee for f in fills if f.ok)
        self.pf._cash(-spent, f"{strategy} 回滚：买入花费", None)
        self.pf._cash(spent - loss - residual_cost, f"{strategy} 回滚：卖出收回", None)
        self.pf.db.commit()
        return loss, residual_cost

    # ------------------------------------------------------------------ A3
    def execute_a3(self, ev: NegRiskEvent, opp: Opportunity, max_capital: float) -> ExecResult:
        if self.trader.is_live and not self.cfg.execution.a3_live_enabled:
            return ExecResult(False, "A3 实盘未开启（execution.a3_live_enabled: false）")
        if not ev.neg_risk_market_id or any(o.question_index is None for o in ev.outcomes):
            return ExecResult(False, "缺少 negRiskMarketID / questionID，无法 convert")
        shares = _floor2(min(opp.shares, max_capital))
        min_size = max(o.min_size for o in ev.outcomes)
        if shares < min_size:
            return ExecResult(False, f"缩量后 {shares} 股低于最小下单量 {min_size}")

        # 1) 在第一个结果上 split：shares pUSD → YES_0 + NO_0
        # 2) NO_0 转换为其余每个题目的 YES → 得到一整套 YES
        first = ev.outcomes[0]
        try:
            self.trader.split(first.condition_id, shares)
            self.trader.convert(ev.neg_risk_market_id, 1 << first.question_index, shares)
        except Exception as e:  # noqa: BLE001 链上步骤失败：资金仍在（pUSD 或整套），记录并停止
            self.pf.record_execution(strategy="A3", event_id=ev.event_id, ok=False, rolled_back=False,
                                     detail=f"链上步骤失败：{e}")
            return ExecResult(False, f"A3 链上 split/convert 失败：{e}")

        legs_all = [PosLeg(o.yes_token, o.name, shares, 1.0 / len(ev.outcomes), o.condition_id, o.market_id)
                    for o in ev.outcomes]
        pid = self.pf.open_position(strategy="A3", event_id=ev.event_id, slug=ev.slug, title=ev.title,
                                    legs=legs_all, shares=shares, cost=shares * 1.0, expected_payout=shares * 1.0,
                                    meta={"neg_risk_market_id": ev.neg_risk_market_id})
        # 3) 整套 YES 按规划的最差买价 FOK 卖出
        orders = [OrderReq(o.yes_token, "SELL", round(max(o.tick, leg["worst_price"]
                                                          - self.cfg.execution.slippage_ticks * o.tick), 6),
                           shares, o.fees, "FOK") for o, leg in zip(ev.outcomes, opp.legs)]
        fills = self.trader.post_batch(orders)
        sold = sum(f.notional - f.fee for f in fills if f.ok)
        if all(f.ok for f in fills):
            pnl = self.pf.close_position(pid, proceeds=sold, status="closed", reason="A3 铸造卖出")
            self.pf.record_execution(strategy="A3", event_id=ev.event_id, ok=True, rolled_back=False)
            return ExecResult(True, f"A3 铸造并卖出 {shares} 套，收入 ${sold:.2f}", pid, pnl)
        if not any(f.ok for f in fills):
            # 一条都没卖出去：手上是完整的一整套 YES，结算时必兑付 $1/套，转为 A1 类持仓
            self.pf.db.execute("UPDATE positions SET strategy='A1', meta_json=? WHERE id=?",
                               ('{"from": "A3 卖出失败，持有整套"}', pid))
            self.pf.record_execution(strategy="A3", event_id=ev.event_id, ok=False, rolled_back=False,
                                     detail="卖出全部失败，持有整套至结算或止盈")
            self.pf.db.commit()
            return ExecResult(False, "A3 卖出失败，已持有整套（结算必兑付，资金被占用）", pid)
        # 部分卖出：卖掉的入账，剩下的腿是方向性敞口 → RESIDUAL
        unsold = [PosLeg(o.yes_token, o.name, shares, 1.0 / len(ev.outcomes), o.condition_id, o.market_id)
                  for o, f in zip(ev.outcomes, fills) if not f.ok]
        basis = shares * 1.0 * len(unsold) / len(ev.outcomes)
        self.pf.close_position(pid, proceeds=sold + basis, status="closed", reason="A3 部分卖出")
        self.pf.open_position(strategy="RESIDUAL", event_id=ev.event_id, slug=ev.slug, title=ev.title,
                              legs=unsold, shares=0, cost=basis, expected_payout=0, meta={"from": "A3"})
        self.pf.record_execution(strategy="A3", event_id=ev.event_id, ok=False, rolled_back=True,
                                 detail=f"部分卖出，残留 {len(unsold)} 条腿")
        return ExecResult(False, f"A3 只卖出部分腿，{len(unsold)} 条残留交给离场模块", pid)
