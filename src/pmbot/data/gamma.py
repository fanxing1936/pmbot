"""从 Gamma API 拉取活跃事件，并整理出 negRisk 互斥事件的"整套"结构。"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone

from ..http import GAMMA, Http
from ..pricing.fees import FeeSchedule

log = logging.getLogger(__name__)


@dataclass
class Outcome:
    market_id: str
    name: str
    yes_token: str
    no_token: str
    fees: FeeSchedule
    min_size: float
    tick: float
    condition_id: str = ""
    question_index: int | None = None   # negRisk 题目序号 = questionID 最后一个字节（链上 convert 要用）


@dataclass
class NegRiskEvent:
    event_id: str
    slug: str
    title: str
    end: datetime | None
    augmented: bool
    neg_risk_market_id: str = ""
    outcomes: list[Outcome] = field(default_factory=list)
    skip_reason: str | None = None   # 不为 None 表示这个事件不可交易

    def hours_to_end(self, now: datetime | None = None) -> float | None:
        if not self.end:
            return None
        now = now or datetime.now(timezone.utc)
        return (self.end - now).total_seconds() / 3600


def _parse_dt(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def _jl(v):
    if isinstance(v, str):
        try:
            return json.loads(v)
        except ValueError:
            return None
    return v


def _qindex(qid: str | None) -> int | None:
    if not qid or len(qid) < 4:
        return None
    try:
        return int(qid[-2:], 16)
    except ValueError:
        return None


def iter_active_event_pages(http: Http, page_size: int = 100, max_pages: int = 400):
    """用 keyset 分页逐页拉取 active 且未关闭的事件（一次只在内存里放一页）。"""
    cursor = None
    for _ in range(max_pages):
        params = {"active": "true", "closed": "false", "limit": page_size}
        if cursor:
            params["after_cursor"] = cursor  # 响应里叫 next_cursor，请求参数叫 after_cursor（已实测）
        d = http.get(f"{GAMMA}/events/keyset", params=params)
        evs = d.get("events") or []
        yield evs
        cursor = d.get("next_cursor")
        if not cursor or not evs:
            break


def fetch_active_events(http: Http, page_size: int = 100, max_pages: int = 400) -> list[dict]:
    """拉取全部 active 事件（会把所有原始数据放进内存，常驻程序请用 load_negrisk_events）。"""
    return [e for page in iter_active_event_pages(http, page_size, max_pages) for e in page]


def load_negrisk_events(http: Http) -> tuple[list["NegRiskEvent"], int]:
    """逐页拉取，只保留 negRisk 事件，原始数据用完即丢。返回 (negRisk 事件, 活跃事件总数)。

    全部活跃事件约 1.5 万个、每个带完整市场数据，一次性放进内存会占 1–2GB；逐页处理只需几十 MB。
    """
    out: list[NegRiskEvent] = []
    total = 0
    for page in iter_active_event_pages(http):
        total += len(page)
        out.extend(build_negrisk_event(e) for e in page if e.get("negRisk") or e.get("enableNegRisk"))
    return out, total


def build_negrisk_event(e: dict) -> NegRiskEvent:
    """把 Gamma 的事件转成整套结构，并标出不可交易的原因。"""
    ev = NegRiskEvent(
        event_id=str(e.get("id")),
        slug=e.get("slug", ""),
        title=e.get("title", ""),
        end=_parse_dt(e.get("endDate")),
        augmented=bool(e.get("negRiskAugmented")),
        neg_risk_market_id=e.get("negRiskMarketID") or "",
    )
    markets = e.get("markets") or []
    for m in markets:
        prices = _jl(m.get("outcomePrices")) or []
        if m.get("closed"):
            # 已关闭的结果：判为 NO 的可以从整套中剔除；判为 YES 说明事件已经有结果了
            if prices and str(prices[0]) in ("1", "1.0"):
                ev.skip_reason = "已有结果判为 YES"
                return ev
            continue
        if m.get("version") not in (None, "v1"):
            ev.skip_reason = "Protocol V2 市场（position id 体系），暂不支持"
            return ev
        if m.get("negRiskOther"):
            ev.augmented = True  # 含 Other 结果，按增强型处理
        if not m.get("active") or not m.get("acceptingOrders") or not m.get("enableOrderBook", True):
            ev.skip_reason = f"结果『{m.get('groupItemTitle') or m.get('question')}』当前不接受下单"
            return ev
        toks = _jl(m.get("clobTokenIds")) or []
        outs = _jl(m.get("outcomes")) or []
        if len(toks) != 2 or (outs and str(outs[0]).lower() != "yes"):
            ev.skip_reason = "token 结构异常"
            return ev
        ev.outcomes.append(Outcome(
            market_id=str(m.get("id")),
            name=m.get("groupItemTitle") or m.get("question") or "",
            yes_token=toks[0],
            no_token=toks[1],
            fees=FeeSchedule.from_market(m),
            min_size=float(m.get("orderMinSize") or 0),
            tick=float(m.get("orderPriceMinTickSize") or 0.01),
            condition_id=m.get("conditionId") or "",
            question_index=_qindex(m.get("questionID")),
        ))
    if len(ev.outcomes) < 2:
        ev.skip_reason = ev.skip_reason or "可交易结果少于 2 个"
    return ev


def fetch_markets_by_condition(http: Http, condition_ids: list[str]) -> dict[str, dict]:
    """按 conditionId 查市场。Gamma 默认只返回未关闭的，关闭的要加 closed=true，所以查两次合并（已实测）。"""
    out: dict[str, dict] = {}
    for i in range(0, len(condition_ids), 50):
        ch = condition_ids[i:i + 50]
        for extra in ([], [("closed", "true")]):
            rows = http.get(f"{GAMMA}/markets", params=[("condition_ids", c) for c in ch] + [("limit", 500)] + extra)
            for m in rows or []:
                out[m.get("conditionId")] = m
    return out


def market_resolution(m: dict) -> float | None:
    """已结算返回 YES 的兑付价（1/0/0.5），未结算返回 None。"""
    if not m or not m.get("closed") or m.get("umaResolutionStatus") not in (None, "resolved"):
        return None
    prices = _jl(m.get("outcomePrices")) or []
    try:
        return float(prices[0])
    except (IndexError, ValueError):
        return None


def negrisk_events(raw_events: list[dict]) -> list[NegRiskEvent]:
    return [build_negrisk_event(e) for e in raw_events if e.get("negRisk") or e.get("enableNegRisk")]
