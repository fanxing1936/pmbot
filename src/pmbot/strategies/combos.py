"""策略 B：组合（Combos）错价。资金占比小，单笔小。

流程：
1. 拉取可组合的市场列表（公开接口，不需要密钥），记录单腿价格到历史库（source='live'，供校准）
2. 挑选 k 条来自**不同事件**的腿（同一事件的腿明显相关，直接排除）
3. 公允价 = Π 校准后的单腿概率（独立假设）
4. 向做市商询价（需要 Builder API Key）；报价比公允价低足够多 → quote_only 模式只记录，trade 模式接受
5. 持仓定期询 SELL 价，达到止盈线就卖出；所有腿结算后按结果入账

这不是套利，是在"单腿价格基本准确"前提下的正期望下注。单笔大概率归零，靠小额、多笔分散。
"""
from __future__ import annotations

import json
import logging
import random
import sqlite3
import time
from collections import deque
from dataclasses import dataclass
from itertools import islice

from ..config import Settings
from ..data.gamma import fetch_markets_by_condition, market_resolution
from ..history.store import Calibrator, HistoryStore
from ..http import GAMMA, Http
from ..portfolio import Portfolio, PosLeg
from ..pricing.fees import FeeSchedule
from ..risk import RiskManager

log = logging.getLogger(__name__)
COMBO_FEE = FeeSchedule(rate=0.05)   # 官方：组合统一按 0.05 收 taker 费
OBS_EVERY_SEC = 3600

QUOTE_SCHEMA = """
CREATE TABLE IF NOT EXISTS combo_quotes (
  id INTEGER PRIMARY KEY, ts REAL, mode TEXT, direction TEXT, legs_json TEXT,
  fair_raw REAL, fair_cal REAL, quote_price REAL, amount REAL, edge REAL, edge_pct REAL,
  decision TEXT, reason TEXT
);
"""


@dataclass
class ComboLeg:
    market_id: str
    condition_id: str
    title: str
    position_id: str
    price: float
    event_id: str = ""


class ComboEngine:
    def __init__(self, cfg: Settings, portfolio: Portfolio, risk: RiskManager, store: HistoryStore,
                 secure_client=None, public_client=None, alert=None):
        self.cfg = cfg
        self.c = cfg.combos
        self.pf = portfolio
        self.risk = risk
        self.store = store
        self.secure = secure_client          # 询价/成交需要（Builder API Key）
        self.public = public_client
        self.http = Http()
        self.alert = alert or (lambda m: None)
        self.legs: list[ComboLeg] = []
        self._event_cache: dict[str, str] = {}
        self._quote_times: deque[float] = deque()
        self._warned_no_key = False
        self.db = sqlite3.connect(cfg.db_path, check_same_thread=False, timeout=30)
        self.db.executescript(QUOTE_SCHEMA)
        self.calib = Calibrator(store, cfg.history.weight) if self.c.use_calibration else None

    # ------------------------------------------------------------ 市场
    def refresh_markets(self) -> int:
        if self.public is None:
            from polymarket import PublicClient
            self.public = PublicClient()
        legs = []
        items = (m for page in self.public.list_combo_markets(page_size=100) for m in page.items)
        for m in islice(items, 3000):
            y = m.outcomes.yes
            if y.price is None or not y.position_id:
                continue
            legs.append(ComboLeg(str(m.id), m.condition_id, m.title, y.position_id, float(y.price)))
        self.legs = legs
        now = time.time()
        rows = [("live", l.condition_id, l.position_id, now, l.price, None) for l in legs
                if now - self.store.last_obs_ts("live", l.condition_id) > OBS_EVERY_SEC and 0 < l.price < 1]
        if rows:
            self.store.add_obs(rows)
        return len(legs)

    def _event_of(self, leg: ComboLeg) -> str:
        if leg.market_id not in self._event_cache:
            try:
                r = self.http.get(f"{GAMMA}/markets", params={"id": leg.market_id})
                evs = (r[0].get("events") if r else None) or []
                self._event_cache[leg.market_id] = str(evs[0].get("id")) if evs else leg.market_id
            except RuntimeError:
                self._event_cache[leg.market_id] = leg.market_id
        return self._event_cache[leg.market_id]

    def candidates(self, n: int = 20) -> list[list[ComboLeg]]:
        pool = [l for l in self.legs if self.c.leg_price_min <= l.price <= self.c.leg_price_max]
        random.shuffle(pool)
        out = []
        for _ in range(n * 5):
            if len(out) >= n or len(pool) < self.c.legs:
                break
            pick, events = [], set()
            for l in random.sample(pool, min(len(pool), self.c.legs * 4)):
                ev = self._event_of(l)
                if ev in events:
                    continue
                events.add(ev)
                pick.append(l)
                if len(pick) == self.c.legs:
                    break
            if len(pick) == self.c.legs:
                out.append(pick)
        return out

    def fair(self, legs: list[ComboLeg]) -> tuple[float, float]:
        raw = cal = 1.0
        for l in legs:
            raw *= l.price
            cal *= self.calib.prob(l.price) if self.calib else l.price
        return raw, cal

    # ------------------------------------------------------------ 询价
    def _rate_ok(self) -> bool:
        now = time.time()
        while self._quote_times and now - self._quote_times[0] > 60:
            self._quote_times.popleft()
        return len(self._quote_times) < self.c.max_quotes_per_min

    def _log_quote(self, **kw) -> None:
        kw.setdefault("ts", time.time())
        kw.setdefault("mode", self.cfg.mode)
        cols = ",".join(kw)
        self.db.execute(f"INSERT INTO combo_quotes({cols}) VALUES({','.join('?' * len(kw))})", list(kw.values()))
        self.db.commit()

    def step(self) -> str | None:
        """做一次询价（受频率限制）。返回给用户看的消息。"""
        if not self.legs:
            return None
        cands = self.candidates(1)
        if not cands:
            return None
        legs = cands[0]
        raw, cal = self.fair(legs)
        legs_json = json.dumps([l.__dict__ for l in legs], ensure_ascii=False)
        if self.secure is None:
            if not self._warned_no_key:
                log.warning("组合询价需要 Builder API Key（.env 里的 PM_BUILDER_API_KEY 等）；目前只记录公允价")
                self._warned_no_key = True
            self._log_quote(direction="BUY", legs_json=legs_json, fair_raw=raw, fair_cal=cal,
                            decision="no_key", reason="没有 Builder API Key，无法询价")
            return None
        if not self._rate_ok():
            return None
        amount = self.c.max_usd_per_combo
        self._quote_times.append(time.time())
        res = self.secure.request_combo_quote(leg_position_ids=[l.position_id for l in legs],
                                              direction="BUY", amount=str(amount))
        q = res.quote
        if q is None:
            self._log_quote(direction="BUY", legs_json=legs_json, fair_raw=raw, fair_cal=cal, amount=amount,
                            decision="no_quote", reason=str(res.reason))
            return None
        px = float(q.blended_price)
        fee = COMBO_FEE.per_share(px)
        edge = cal - px - fee
        edge_pct = edge / cal if cal > 0 else 0
        good = edge >= self.c.min_edge_usd and edge_pct >= self.c.min_edge_pct
        decision, reason = "skip", f"优势 {edge:+.4f}（{edge_pct:+.1%}）不足"
        msg = None
        if good:
            rd = self.risk.check(strategy="COMBO", event_id="combo:" + "|".join(l.condition_id for l in legs),
                                 capital=amount)
            if not rd.ok or rd.max_capital < amount:
                decision, reason = "risk_block", rd.reason or "额度不足"
            elif self.c.mode == "quote_only":
                decision, reason = "would_accept", "quote_only 模式，只记录"
            else:
                decision, reason, msg = self._accept(q, legs, amount, px, cal)
        self._log_quote(direction="BUY", legs_json=legs_json, fair_raw=raw, fair_cal=cal, quote_price=px,
                        amount=amount, edge=edge, edge_pct=edge_pct, decision=decision, reason=reason)
        return msg

    def _accept(self, q, legs: list[ComboLeg], amount: float, px: float, fair: float):
        shares = amount / px if px > 0 else 0
        cost = float(q.total_required) if getattr(q, "total_required", None) else amount * (1 + 0.05 * (1 - px))
        if self.cfg.mode == "live":
            acc = self.secure.accept_combo_quote(q)
            if acc.status == "failed":
                return "accept_failed", str(acc.reason), None
            fill = self.secure.wait_for_combo_fill(rfq_id=q.rfq_id, timeout=60)
            if getattr(fill, "status", "") not in ("filled", "confirmed"):
                return "accept_failed", f"成交状态 {getattr(fill, 'status', '?')}", None
        pid = self.pf.open_position(
            strategy="COMBO", event_id="combo:" + q.rfq_id, slug="combo", title=" × ".join(l.title[:30] for l in legs),
            legs=[PosLeg(l.position_id, l.title, shares, l.price, l.condition_id, l.market_id) for l in legs],
            shares=shares, cost=cost, expected_payout=shares * fair,
            meta={"rfq_id": q.rfq_id, "position_id": q.position_id, "quote_price": px})
        self.pf.record_execution(strategy="COMBO", event_id="combo:" + q.rfq_id, ok=True, rolled_back=False)
        return "accepted", "", f"组合 #{pid} 买入 {len(legs)} 腿 @ {px:.3f}（公允 {fair:.3f}），成本 ${cost:.2f}"

    # ------------------------------------------------------------ 持仓管理
    def manage_positions(self) -> list[str]:
        msgs = []
        for p in self.pf.open_positions("COMBO"):
            try:
                m = self._settle(p) or self._take_profit(p)
                if m:
                    msgs.append(m)
            except Exception as e:  # noqa: BLE001
                log.warning("组合 #%d 处理出错：%s", p.id, e)
        return msgs

    def _settle(self, p) -> str | None:
        res = fetch_markets_by_condition(self.http, [l.condition_id for l in p.legs])
        outs = [market_resolution(res.get(l.condition_id)) for l in p.legs]
        if any(o == 0.0 for o in outs):
            payout = 0.0          # 任何一条腿输，组合归零（不用等其他腿）
        elif all(o is not None for o in outs):
            payout = p.shares
            for o in outs:
                payout *= o
        else:
            return None
        pnl = self.pf.close_position(p.id, proceeds=payout, status="settled", reason="组合结算")
        return f"组合 #{p.id} 结算：兑付 ${payout:.2f}，盈亏 ${pnl:+.2f}"

    def _take_profit(self, p) -> str | None:
        if self.secure is None or not self._rate_ok():
            return None
        self._quote_times.append(time.time())
        res = self.secure.request_combo_quote(leg_position_ids=[l.token for l in p.legs], direction="SELL",
                                              size=f"{p.shares:.2f}")
        q = res.quote
        if q is None:
            return None
        net = float(q.net_receive) if getattr(q, "net_receive", None) else p.shares * float(q.blended_price)
        if net < p.cost * (1 + self.c.take_profit_pct):
            return None
        if self.cfg.mode == "live":
            acc = self.secure.accept_combo_quote(q)
            if acc.status == "failed":
                return None
        pnl = self.pf.close_position(p.id, proceeds=net, status="closed", reason="组合止盈")
        return f"组合 #{p.id} 止盈卖出：收入 ${net:.2f}，盈亏 ${pnl:+.2f}"


def resolve_live_observations(store: HistoryStore, http: Http | None = None) -> int:
    """给实时记录的价格回填结算结果（主动积累的校准样本）。"""
    http = http or Http()
    keys = store.pending_live_markets()
    if not keys:
        return 0
    res = fetch_markets_by_condition(http, keys)
    n = 0
    for k in keys:
        r = market_resolution(res.get(k))
        if r in (0.0, 1.0):
            store.set_outcome("live", k, r)
            n += 1
    return n
