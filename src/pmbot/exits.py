"""离场管理：主动止盈、残留仓位清理、结算兑付。"""
from __future__ import annotations

import json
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
                 fee_lookup=None, hours_lookup=None):
        self.cfg = cfg
        self.trader = trader
        self.pf = portfolio
        self.http = http or Http()
        self._last_res_check: dict[int, float] = {}
        # token -> FeeSchedule（由引擎从事件列表提供；查不到按 0.05 保守估计）
        self.fee_lookup = fee_lookup or (lambda token: FeeSchedule(rate=0.05))
        # event_id -> 距离结算的小时数（查不到返回 None，就不做"换仓"判断）
        self.hours_lookup = hours_lookup or (lambda event_id: None)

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
        """持仓按当前买盘逐档卖出的扣费价值（保守估计）。组合没有公开盘口，按成本计。

        盘口没拉全就抛异常，这一次不记资金曲线：断网时持仓并没有变成 0。
        """
        pos = self.pf.open_positions()
        tokens = [l.token for p in pos if p.strategy != "COMBO" for l in p.legs]
        books = self.trader.books(tokens, strict=True) if tokens else {}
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
        if potential <= 0:
            return None
        reason = "A1 提前止盈"
        if gain < self.cfg.exits.a1_capture_ratio * potential:
            if not self._should_recycle(p, fill.net, gain):
                return None
            reason = "A1 换仓离场"
        orders = [OrderReq(l.token, "SELL", acc["worst_price"], round(p.shares, 2), self.fee_lookup(l.token), "FOK")
                  for l, acc in zip(p.legs, fill.per_leg)]
        fills = self.trader.post_batch(orders)
        sold = sum(f.notional - f.fee for f in fills if f.ok)
        if all(f.ok for f in fills):
            pnl = self.pf.close_position(p.id, proceeds=sold, status="closed", reason=reason)
            return f"#{p.id} {reason}：收入 ${sold:.2f}，盈亏 ${pnl:+.2f}（{p.title[:40]}）"
        # 部分卖出：卖掉的入账，剩下的变残留
        unsold = [l for l, f in zip(p.legs, fills) if not f.ok]
        basis = p.cost * len(unsold) / len(p.legs)
        self.pf.close_position(p.id, proceeds=sold + basis, status="closed", reason="A1 止盈部分成交")
        self.pf.open_position(strategy="RESIDUAL", event_id=p.event_id, slug=p.slug, title=p.title, legs=unsold,
                              shares=0, cost=basis, expected_payout=0, meta={"from": "A1 止盈"})
        return f"#{p.id} A1 止盈只成交部分腿，{len(unsold)} 条转为残留"

    def _should_recycle(self, p: Position, exit_value: float, gain: float) -> bool:
        """资金紧张时，不亏本就能卖掉、而且继续持有的年化已低于基准门槛的整套 → 卖掉，把钱换给更好的机会。

        继续持有的年化按"现在能卖到的钱"算，不看当初的成本。
        """
        cap = self.cfg.risk.max_total_exposure_pct * self.pf.bankroll
        if gain < 0 or exit_value <= 0 or self.pf.exposure() < self.cfg.exits.recycle_when_used * cap:
            return False
        hours = self.hours_lookup(p.event_id)
        if not hours or hours <= 0:
            return False
        forward = (p.expected_payout - exit_value) / exit_value * 8760 / hours
        # 用基准门槛，不用随占用上升的门槛：卖掉后不一定马上有更好的机会，这条规则也没有历史买盘可以验证
        return forward < self.cfg.strategy_a.min_annualized

    # ---------------------------------------------------------- 残留清理
    def _residual(self, p: Position) -> str | None:
        """残留腿（A1 腿不全留下的方向性敞口）的处理顺序：

        1. 能用不太贵的价格补齐缺的腿 → 补齐，变回一整套（结算必兑付 $1/套）
        2. 能按接近买入价卖回 → 卖回
        3. 超时后 → 持有到结算。甩卖要白付约 15% 的价差，会把整个策略的期望变成负数
           （只有把 residual_hold_max_usd 设成大于 0，超过那个金额的才按买一价清掉）
        """
        m = self._complete_residual(p)
        if m:
            return m
        if p.meta.get("hold"):
            return None   # 已决定持有到结算（结算由 _settle_if_resolved 处理）
        age = time.time() - p.opened_ts
        timed_out = age > self.cfg.exits.residual_timeout_sec
        limit = self.cfg.exits.residual_hold_max_usd
        if timed_out and (limit <= 0 or p.cost <= limit):
            self.pf.db.execute("UPDATE positions SET meta_json=? WHERE id=?",
                               (json.dumps({**p.meta, "hold": True}, ensure_ascii=False), p.id))
            self.pf.db.commit()
            return (f"#{p.id} 残留腿成本 ${p.cost:.2f} 卖不回买入价，持有到结算"
                    f"（不按买一价甩卖，避免白付买卖价差）")
        dump = timed_out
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

    def _complete_residual(self, p: Position) -> str | None:
        """把缺的腿买回来，凑成一整套。整套成本不超过兑付的 (1 + 容忍度) 才做。"""
        missing = p.meta.get("missing") or []
        if not missing or not p.legs:
            return None
        shares = round(min(l.shares for l in p.legs), 2)
        if shares <= 0 or any(abs(l.shares - shares) > 0.01 for l in p.legs):
            return None
        books = self.trader.books([m["token"] for m in missing])
        legs = []
        for m in missing:
            b = books.get(m["token"])
            if not b or not b.asks:
                return None
            legs.append(Leg(m["name"], b.asks, self.fee_lookup(m["token"])))
        # unit_value 取一个很大的数：这里不判断盈利（由下面的总成本判断），只按深度买够股数
        fill = walk_set(legs, side="buy", unit_value=1e6, max_shares=shares)
        if fill.shares + 1e-6 < shares:
            return None
        total = p.cost + fill.net
        if total > shares * (1 + self.cfg.exits.residual_complete_max_loss_pct):
            return None
        orders = [OrderReq(m["token"], "BUY", acc["worst_price"], shares, self.fee_lookup(m["token"]), "FOK")
                  for m, acc in zip(missing, fill.per_leg)]
        fills = self.trader.post_batch(orders)
        got = [(m, f) for m, f in zip(missing, fills) if f.ok]
        if not got:
            return None
        spent = sum(f.notional + f.fee for _, f in got)
        new_legs = list(p.legs) + [PosLeg(m["token"], m["name"], f.shares, f.avg_price, m["condition_id"],
                                          m["market_id"]) for m, f in got]
        still = [m for m, f in zip(missing, fills) if not f.ok]
        # 原残留按成本结转（不计盈亏），连同补进来的腿开一笔新仓
        self.pf.close_position(p.id, proceeds=p.cost, status="closed", reason="补齐缺腿")
        if still:
            self.pf.open_position(strategy="RESIDUAL", event_id=p.event_id, slug=p.slug, title=p.title,
                                  legs=new_legs, shares=0, cost=p.cost + spent, expected_payout=0,
                                  meta={**p.meta, "missing": still})
            return f"#{p.id} 残留补进 {len(got)} 条腿，还缺 {len(still)} 条"
        pid = self.pf.open_position(strategy="A1", event_id=p.event_id, slug=p.slug, title=p.title, legs=new_legs,
                                    shares=shares, cost=p.cost + spent, expected_payout=shares,
                                    meta={"from": "残留补齐"})
        return (f"#{p.id} 残留已补齐成整套 → #{pid}：总成本 ${p.cost + spent:.2f}，"
                f"结算兑付 ${shares:.2f}（{p.title[:40]}）")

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


