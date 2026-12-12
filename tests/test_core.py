from datetime import datetime, timedelta, timezone

import pytest

from pmbot.config import StrategyACfg
from pmbot.data.books import Book, parse_book
from pmbot.data.gamma import build_negrisk_event
from pmbot.pricing.depth import Leg, walk_set
from pmbot.pricing.fees import FeeSchedule
from pmbot.strategies.negrisk_arb import evaluate_event

F5 = FeeSchedule(rate=0.05)
F0 = FeeSchedule(rate=0.0)


# ---------- 手续费 ----------
def test_fee_matches_official_example():
    # 官方：100 股 @0.50，费率 0.05 → $1.25；0.01 → $0.25
    assert F5.fee(100, 0.5) == pytest.approx(1.25)
    assert FeeSchedule(rate=0.01).fee(100, 0.5) == pytest.approx(0.25)


def test_fee_tweet_combo_example():
    # 推文：33 美分的组合，Combos 费率 0.05 → 约 1.1 美分/股
    assert F5.per_share(0.33) == pytest.approx(0.011055)


def test_fee_disabled_and_edges():
    assert FeeSchedule.from_market({"feesEnabled": False}).per_share(0.5) == 0
    assert F5.per_share(0.0) == 0 and F5.per_share(1.0) == 0
    # 缺少 feeSchedule 时按 0.05 保守估计
    assert FeeSchedule.from_market({}).rate == 0.05


# ---------- 深度累加 ----------
def test_walk_buy_stops_when_unprofitable():
    legs = [
        Leg("a", [(0.30, 10), (0.40, 100)], F0),
        Leg("b", [(0.30, 50)], F0),
        Leg("c", [(0.30, 50)], F0),
    ]
    # 前 10 股：0.9/套（有利）；之后 a 变 0.40 → 1.0/套（打平，停止）
    f = walk_set(legs, side="buy", unit_value=1.0)
    assert f.shares == pytest.approx(10)
    assert f.net == pytest.approx(9.0)


def test_walk_buy_respects_fees():
    legs = [Leg("a", [(0.49, 100)], F5), Leg("b", [(0.49, 100)], F5)]
    # 0.98 + 2×0.05×0.49×0.51 = 0.98 + 0.02499 = 1.00499 > 1 → 扣费后无利可图
    assert walk_set(legs, side="buy", unit_value=1.0).shares == 0


def test_walk_buy_notional_cap():
    legs = [Leg("a", [(0.40, 1000)], F0), Leg("b", [(0.40, 1000)], F0)]
    f = walk_set(legs, side="buy", unit_value=1.0, max_notional=80)
    assert f.net == pytest.approx(80)
    assert f.shares == pytest.approx(100)


def test_walk_sell_side():
    legs = [Leg("a", [(0.60, 20), (0.50, 100)], F0), Leg("b", [(0.50, 100)], F0)]
    # 前 20 股：1.10/套 > 1；之后 1.00 打平停止
    f = walk_set(legs, side="sell", unit_value=1.0)
    assert f.shares == pytest.approx(20)
    assert f.net == pytest.approx(22.0)


def test_walk_empty_leg():
    assert walk_set([Leg("a", [], F0), Leg("b", [(0.1, 5)], F0)], side="buy", unit_value=1).shares == 0


# ---------- 盘口解析 ----------
def test_parse_book_sorts_best_first():
    b = parse_book({"asset_id": "t", "asks": [{"price": "0.9", "size": "1"}, {"price": "0.2", "size": "3"}],
                    "bids": [{"price": "0.1", "size": "1"}, {"price": "0.15", "size": "2"}],
                    "min_order_size": "5", "tick_size": "0.01"})
    assert b.asks[0] == (0.2, 3.0) and b.bids[0] == (0.15, 2.0)


# ---------- 事件构建 ----------
def _mk(mid, yes, no, **kw):
    m = {"id": mid, "groupItemTitle": mid, "active": True, "closed": False, "acceptingOrders": True,
         "clobTokenIds": f'["{yes}","{no}"]', "outcomes": '["Yes","No"]', "orderMinSize": 5,
         "feeSchedule": {"rate": 0.0, "exponent": 1}, "feesEnabled": True}
    m.update(kw)
    return m


def _event(markets, augmented=False, hours=48):
    end = (datetime.now(timezone.utc) + timedelta(hours=hours)).isoformat()
    return {"id": "e1", "slug": "e1", "title": "E1", "negRisk": True, "negRiskAugmented": augmented,
            "endDate": end, "markets": markets}


def test_event_drops_resolved_no_and_skips_resolved_yes():
    ev = build_negrisk_event(_event([_mk("a", "ya", "na"), _mk("b", "yb", "nb"),
                                     _mk("c", "yc", "nc", closed=True, outcomePrices='["0","1"]')]))
    assert ev.skip_reason is None and [o.name for o in ev.outcomes] == ["a", "b"]
    ev = build_negrisk_event(_event([_mk("a", "ya", "na"),
                                     _mk("c", "yc", "nc", closed=True, outcomePrices='["1","0"]')]))
    assert ev.skip_reason


def test_event_other_marks_augmented():
    ev = build_negrisk_event(_event([_mk("a", "ya", "na"), _mk("o", "yo", "no", negRiskOther=True)]))
    assert ev.augmented


def _book(tok, asks=(), bids=()):
    return Book(tok, list(asks), list(bids), 0, 5, 0.01)


def test_evaluate_finds_a1_and_respects_augmented():
    raw = _event([_mk("a", "ya", "na"), _mk("b", "yb", "nb"), _mk("c", "yc", "nc")])
    books = {"ya": _book("ya", [(0.30, 100)], [(0.28, 100)]),
             "yb": _book("yb", [(0.30, 100)], [(0.28, 100)]),
             "yc": _book("yc", [(0.30, 100)], [(0.28, 100)])}
    cfg = StrategyACfg(max_usd_per_opp=90, min_profit_usd=0.5, min_profit_pct=0.015)
    opps = evaluate_event(build_negrisk_event(raw), books, cfg)
    assert [o.strategy for o in opps] == ["A1"]
    o = opps[0]
    assert o.capital == pytest.approx(90) and o.shares == pytest.approx(100)
    assert o.profit == pytest.approx(10)
    # 增强型事件被排除
    raw["negRiskAugmented"] = True
    assert evaluate_event(build_negrisk_event(raw), books, cfg) == []


def test_evaluate_finds_a3():
    raw = _event([_mk("a", "ya", "na"), _mk("b", "yb", "nb")])
    books = {"ya": _book("ya", [(0.60, 100)], [(0.56, 100)]),
             "yb": _book("yb", [(0.50, 100)], [(0.48, 100)])}
    opps = evaluate_event(build_negrisk_event(raw), books, StrategyACfg())
    assert [o.strategy for o in opps] == ["A3"]
    assert opps[0].profit == pytest.approx(0.04 * opps[0].shares)


def test_evaluate_skips_near_expiry_and_below_min_size():
    raw = _event([_mk("a", "ya", "na"), _mk("b", "yb", "nb")], hours=2)
    books = {"ya": _book("ya", [(0.30, 100)]), "yb": _book("yb", [(0.30, 100)])}
    assert evaluate_event(build_negrisk_event(raw), books, StrategyACfg()) == []
    raw = _event([_mk("a", "ya", "na"), _mk("b", "yb", "nb")])
    books = {"ya": _book("ya", [(0.30, 3)]), "yb": _book("yb", [(0.30, 3)])}  # 只有 3 股 < 最小 5 股
    assert evaluate_event(build_negrisk_event(raw), books, StrategyACfg(min_profit_usd=0)) == []


def test_walk_records_every_leg_when_book_exhausted():
    # 回归测试：第一条腿吃完时，其余腿的成交量也必须记账
    legs = [Leg(n, [(0.3, 100)], F0) for n in "abc"]
    f = walk_set(legs, side="buy", unit_value=1.0)
    assert [l["shares"] for l in f.per_leg] == [100, 100, 100]
    assert all(l["worst_price"] == 0.3 for l in f.per_leg)
