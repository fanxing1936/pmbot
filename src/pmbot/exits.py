"""离场管理：主动止盈、残留仓位清理、结算兑付。"""
from __future__ import annotations

import logging
import time

from .config import Settings
from .data.gamma import fetch_markets_by_condition, market_resolution
from .execution.traders import OrderReq, Trader
from .http import Http
from .portfolio import Portfolio, Position, PosLeg
from .pricing.depth import Leg, walk_set
from .pricing.fees import FeeSchedule

log = logging.getLogger(__name__)
RESOLUTION_CHECK_SEC = 600


class ExitManager:
    def __init__(self, cfg: Settings, trader: Trader, portfolio: Portfolio, http: Http | None = None,
                 fee_lookup=None):
        self.cfg = cfg
        self.trader = trader
        self.pf = portfolio
        self.http = http or Http()
        self._last_res_check: dict[int, float] = {}
        # token -> FeeSchedule（由引擎从事件列表提供；查不到按 0.05 保守估计）
        self.fee_lookup = fee_lookup or (lambda token: FeeSchedule(rate=0.05))

    def run_once(self) -> list[str]:
        msgs: list[str] = []
        for p in self.pf.open_positions():
            try:
                m = self._settle_if_resolved(p)
                if m:
                    msgs.append(m)
                    continue
                if p.strategy == "A1":
                    m = self._a1_take_profit(p)
                elif p.strategy == "RESIDUAL":
                    m = self._residual(p)
                else:
                    m = None
                if m:
                    msgs.append(m)
            except Exception as e:  # noqa: BLE001 单个仓位出错不影响其他仓位
                log.warning("处理持仓 #%d 出错：%s", p.id, e)
        try:
            self.pf.record_equity(self.mark_to_market())
        except Exception as e:  # noqa: BLE001
            log.warning("资金曲线记录失败：%s", e)
        return msgs

    def mark_to_market(self) -> float:
        """持仓按当前买盘逐档卖出的扣费价值（保守估计）。组合没有公开盘口，按成本计。"""
        pos = self.pf.open_positions()
        tokens = [l.token for p in pos if p.strategy != "COMBO" for l in p.legs]
        books = self.trader.books(tokens) if tokens else {}
        total = 0.0
        for p in pos:
            if p.strategy == "COMBO":
                total += p.cost
                continue
            for l in p.legs:
                b = books.get(l.token)
                if not b or not b.bids:
                    continue
                f = walk_set([Leg(l.name, b.bids, self.fee_lookup(l.token))], side="sell", unit_value=0.0,
                             max_shares=l.shares)
                total += f.net
        return total

    # ---------------------------------------------------------- A1 止盈
    def _a1_take_profit(self, p: Position) -> str | None:
        books = self.trader.books([l.token for l in p.legs])
        legs = []
        for l in p.legs:
            b = books.get(l.token)
            if not b or not b.bids:
                return None
            legs.append(Leg(l.name, b.bids, self.fee_lookup(l.token)))
        fill = walk_set(legs, side="sell", unit_value=0.0, max_shares=p.shares)
        if fill.shares + 1e-6 < p.shares:
            return None  # 深度不够一次性卖完整套
        potential = p.expected_payout - p.cost
        gain = fill.net - p.cost
        if potential <= 0 or gain < self.cfg.exits.a1_capture_ratio * potential:
            return None
        orders = [OrderReq(l.token, "SELL", acc["worst_price"], round(p.shares, 2), self.fee_lookup(l.token), "FOK")
                  for l, acc in zip(p.legs, fill.per_leg)]
        fills = self.trader.post_batch(orders)
        sold = sum(f.notional - f.fee for f in fills if f.ok)
        if all(f.ok for f in fills):
            pnl = self.pf.close_position(p.id, proceeds=sold, status="closed", reason="A1 提前止盈")
            return f"#{p.id} A1 提前止盈：收入 ${sold:.2f}，盈亏 ${pnl:+.2f}（{p.title[:40]}）"
        # 部分卖出：卖掉的入账，剩下的变残留
        unsold = [l for l, f in zip(p.legs, fills) if not f.ok]
        basis = p.cost * len(unsold) / len(p.legs)
        self.pf.close_position(p.id, proceeds=sold + basis, status="closed", reason="A1 止盈部分成交")
        self.pf.open_position(strategy="RESIDUAL", event_id=p.event_id, slug=p.slug, title=p.title, legs=unsold,
                              shares=0, cost=basis, expected_payout=0, meta={"from": "A1 止盈"})
        return f"#{p.id} A1 止盈只成交部分腿，{len(unsold)} 条转为残留"

    # ---------------------------------------------------------- 残留清理
    def _residual(self, p: Position) -> str | None:
        age = time.time() - p.opened_ts
        dump = age > self.cfg.exits.residual_timeout_sec
        floor_pct = 1 - self.cfg.execution.rollback_max_loss_pct
        orders = [OrderReq(l.token, "SELL", 0.001 if dump else max(0.001, round(l.avg_price * floor_pct, 4)),
                           round(l.shares, 2), self.fee_lookup(l.token), "FAK") for l in p.legs]
        fills = self.trader.post_batch(orders)
        if not any(f.ok for f in fills):
            return None
        proceeds = sum(f.notional - f.fee for f in fills if f.ok)
        remain = []
        for l, f in zip(p.legs, fills):
            left = l.shares - (f.shares if f.ok else 0)
            if left > 0.01:
                remain.append(PosLeg(l.token, l.name, left, l.avg_price, l.condition_id, l.market_id))
        basis_left = sum(l.shares * l.avg_price for l in remain)
        pnl = self.pf.close_position(p.id, proceeds=proceeds + basis_left, status="closed",
                                     reason="残留清理" + ("（超时按市价）" if dump else ""))
        if remain:
            self.pf.open_position(strategy="RESIDUAL", event_id=p.event_id, slug=p.slug, title=p.title,
                                  legs=remain, shares=0, cost=basis_left, expected_payout=0, meta=p.meta)
        return f"#{p.id} 残留清理：收回 ${proceeds:.2f}，盈亏 ${pnl:+.2f}"

    # ---------------------------------------------------------- 结算
    def _settle_if_resolved(self, p: Position) -> str | None:
        now = time.time()
        if now - self._last_res_check.get(p.id, 0) < RESOLUTION_CHECK_SEC:
            return None
        self._last_res_check[p.id] = now
        if p.strategy == "COMBO":
            return None  # 组合由 combos 模块结算
        cids = sorted({l.condition_id for l in p.legs if l.condition_id})
        if not cids:
            return None
        by_cid = fetch_markets_by_condition(self.http, cids)
        payout = 0.0
        for l in p.legs:
            yes_px = market_resolution(by_cid.get(l.condition_id))
            if yes_px is None:
                return None  # 还有腿没结算
            payout += l.shares * yes_px
        for c in cids:
            try:
                self.trader.redeem(c)
            except Exception as e:  # noqa: BLE001
                log.warning("redeem %s 失败：%s（稍后可在菜单里手动兑付）", c[:10], e)
        pnl = self.pf.close_position(p.id, proceeds=payout, status="settled", reason="结算兑付")
        return f"#{p.id} {p.strategy} 已结算：兑付 ${payout:.2f}，盈亏 ${pnl:+.2f}（{p.title[:40]}）"


