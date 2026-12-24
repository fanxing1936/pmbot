"""执行、回滚、风控、离场、校准的单元测试。全部用假的 Trader，不连网、不下单。"""
import time
from dataclasses import replace

import pytest

from pmbot.config import Settings, StrategyACfg
from pmbot.data.books import Book
from pmbot.data.gamma import NegRiskEvent, Outcome
from pmbot.execution.executor import Executor
from pmbot.execution.traders import Fill, OrderReq, simulate_fill
from pmbot.exits import ExitManager
from pmbot.history.store import Calibrator, HistoryStore
from pmbot.portfolio import Portfolio, PosLeg
from pmbot.pricing.fees import FeeSchedule
from pmbot.risk import RiskManager
from pmbot.strategies.negrisk_arb import evaluate_event

F0 = FeeSchedule(rate=0.0)


class FakeTrader:
    """按给定盘口撮合；fail_tokens 里的 token 的 FOK 买单一律失败。"""
    is_live = False

    def __init__(self, books, fail_tokens=()):
        self._books = books
        self.fail = set(fail_tokens)
        self.calls = []

    def books(self, tokens, strict=False):
        return {t: self._books[t] for t in tokens if t in self._books}

    def post_batch(self, orders):
        out = []
        for o in orders:
            self.calls.append((o.side, o.token, o.price, o.shares, o.kind))
            if o.side == "BUY" and o.token in self.fail:
                out.append(Fill(False, error="fok_not_filled"))
            else:
                out.append(simulate_fill(self._books.get(o.token), o))
        return out

    def split(self, *a):
        self.calls.append(("split", *a))

    def convert(self, *a):
        self.calls.append(("convert", *a))

    def redeem(self, *a):
        self.calls.append(("redeem", *a))


def _ev(n=3):
    return NegRiskEvent("e1", "e1", "E1", None, False, "0x" + "ab" * 32,
                        [Outcome(str(i), f"o{i}", f"y{i}", f"n{i}", F0, 5, 0.01, f"c{i}", i) for i in range(n)])


def _book(tok, asks=(), bids=()):
    return Book(tok, list(asks), list(bids), 0, 5, 0.01)


@pytest.fixture
def setup(tmp_path):
    cfg = Settings(db_path=tmp_path / "t.db", history_db_path=tmp_path / "h.db",
                   strategy_a=StrategyACfg(min_profit_usd=0.1))
    pf = Portfolio(cfg.db_path, "paper", cfg.bankroll_usd)
    return cfg, pf


def test_simulate_fill_fok_and_fak():
    b = _book("t", asks=[(0.3, 5), (0.35, 10)])
    assert simulate_fill(b, OrderReq("t", "BUY", 0.3, 8, F0, "FOK")).ok is False
    f = simulate_fill(b, OrderReq("t", "BUY", 0.35, 8, F0, "FOK"))
    assert f.ok and f.notional == pytest.approx(5 * 0.3 + 3 * 0.35)
    f = simulate_fill(b, OrderReq("t", "BUY", 0.3, 8, F0, "FAK"))
    assert f.ok and f.shares == 5


def test_a1_success_opens_position(setup):
    cfg, pf = setup
    ev = _ev()
    books = {f"y{i}": _book(f"y{i}", asks=[(0.3, 100)], bids=[(0.28, 100)]) for i in range(3)}
    opp = evaluate_event(ev, books, cfg.strategy_a)[0]
    res = Executor(cfg, FakeTrader(books), pf).execute_a1(ev, opp, opp.capital)
    assert res.ok
    p = pf.open_positions()[0]
    assert p.strategy == "A1" and p.shares == pytest.approx(100) and p.cost == pytest.approx(90)
    assert pf.cash() == pytest.approx(1800 - 90)


def test_a1_partial_fail_rolls_back(setup):
    cfg, pf = setup
    ev = _ev()
    books = {f"y{i}": _book(f"y{i}", asks=[(0.3, 100)], bids=[(0.29, 100)]) for i in range(3)}
    opp = evaluate_event(ev, books, cfg.strategy_a)[0]
    tr = FakeTrader(books, fail_tokens={"y2"})
    res = Executor(cfg, tr, pf).execute_a1(ev, opp, opp.capital)
    assert not res.ok
    sells = [c for c in tr.calls if c[0] == "SELL"]
    assert len(sells) == 2                           # 已成交的两条腿被卖掉
    assert pf.open_positions() == []
    # 每条腿买 0.30 卖 0.29，100 股 × 2 腿 → 损失 $2
    assert pf.cash() == pytest.approx(1800 - 2.0)
    assert pf.realized_pnl_today() == pytest.approx(-2.0)


def test_a1_rollback_leaves_residual_when_unsellable(setup):
    cfg, pf = setup
    ev = _ev()
    books = {f"y{i}": _book(f"y{i}", asks=[(0.3, 100)], bids=[]) for i in range(3)}   # 没有买盘
    opp = evaluate_event(ev, books, cfg.strategy_a)[0]
    Executor(cfg, FakeTrader(books, fail_tokens={"y2"}), pf).execute_a1(ev, opp, opp.capital)
    res = pf.open_positions("RESIDUAL")
    assert len(res) == 1 and len(res[0].legs) == 2
    assert pf.cash() == pytest.approx(1800 - 60)     # 60 美元变成了残留仓位


def test_a3_paper_mint_and_sell(setup):
    cfg, pf = setup
    ev = _ev(2)
    books = {"y0": _book("y0", asks=[(0.6, 100)], bids=[(0.56, 100)]),
             "y1": _book("y1", asks=[(0.5, 100)], bids=[(0.48, 100)])}
    opp = evaluate_event(ev, books, cfg.strategy_a)[0]
    assert opp.strategy == "A3"
    tr = FakeTrader(books)
    res = Executor(cfg, tr, pf).execute_a3(ev, opp, 90)
    assert res.ok
    assert ("split", "c0", 90.0) in tr.calls
    assert ("convert", ev.neg_risk_market_id, 1, 90.0) in tr.calls
    assert pf.cash() == pytest.approx(1800 + 90 * 0.04)


def test_a3_blocked_in_live_by_default(setup):
    cfg, pf = setup
    ev = _ev(2)
    tr = FakeTrader({})
    tr.is_live = True
    books = {"y0": _book("y0", bids=[(0.56, 100)]), "y1": _book("y1", bids=[(0.48, 100)])}
    opp = evaluate_event(ev, books, cfg.strategy_a)[0]
    assert not Executor(cfg, tr, pf).execute_a3(ev, opp, 90).ok
    assert tr.calls == []


def test_risk_limits(setup, tmp_path):
    cfg, pf = setup
    rm = RiskManager(cfg, pf)
    d = rm.check(strategy="A1", event_id="x", capital=500)
    assert d.ok and d.max_capital == pytest.approx(90)       # 单笔上限
    pf.open_position(strategy="A1", event_id="x", slug="", title="", legs=[], shares=1, cost=170,
                     expected_payout=1)
    d = rm.check(strategy="A1", event_id="x", capital=50)
    assert d.ok and d.max_capital == pytest.approx(10)       # 单事件 10% = 180，已用 170
    # 紧急停止
    ks = tmp_path / "STOP"
    cfg2 = replace(cfg, risk=replace(cfg.risk, kill_switch_file=str(ks)))
    ks.write_text("x")
    assert not RiskManager(cfg2, pf).check(strategy="A1", event_id="y", capital=10).ok


def test_daily_loss_stop(setup):
    cfg, pf = setup
    pid = pf.open_position(strategy="A1", event_id="z", slug="", title="", legs=[], shares=1, cost=100,
                           expected_payout=1)
    pf.close_position(pid, proceeds=40, status="closed", reason="test")   # 亏 60 > 1800×3% = 54
    assert RiskManager(cfg, pf).halted()


def test_exit_a1_take_profit(setup):
    cfg, pf = setup
    ev = _ev()
    books = {f"y{i}": _book(f"y{i}", asks=[(0.3, 100)], bids=[(0.3, 100)]) for i in range(3)}
    opp = evaluate_event(ev, books, cfg.strategy_a)[0]
    Executor(cfg, FakeTrader(books), pf).execute_a1(ev, opp, opp.capital)
    # 买盘涨到每条腿 0.33 → 整套卖出 99，成本 90，潜在 10 → 捕获 90% ≥ 80%
    up = {f"y{i}": _book(f"y{i}", bids=[(0.33, 100)]) for i in range(3)}
    em = ExitManager(cfg, FakeTrader(up), pf, fee_lookup=lambda t: F0)
    em._last_res_check = {p.id: time.time() for p in pf.open_positions()}   # 跳过结算查询（不连网）
    msgs = em.run_once()
    assert msgs and "止盈" in msgs[0]
    assert pf.open_positions() == []
    assert pf.cash() == pytest.approx(1800 + 9)


def test_exit_a1_holds_when_not_enough(setup):
    cfg, pf = setup
    ev = _ev()
    books = {f"y{i}": _book(f"y{i}", asks=[(0.3, 100)], bids=[(0.31, 100)]) for i in range(3)}
    opp = evaluate_event(ev, books, cfg.strategy_a)[0]
    Executor(cfg, FakeTrader(books), pf).execute_a1(ev, opp, opp.capital)
    em = ExitManager(cfg, FakeTrader(books), pf, fee_lookup=lambda t: F0)
    em._last_res_check = {p.id: time.time() for p in pf.open_positions()}
    assert em.run_once() == []                                # 只能拿到 30% 的利润，继续持有
    assert len(pf.open_positions()) == 1


def test_calibrator_weights(tmp_path):
    s = HistoryStore(tmp_path / "h.db")
    # 历史：0.60–0.65 区间 100 个样本全部兑现；实时：同区间 30 个全部没兑现
    s.add_obs([("github", f"m{i}", "t", i, 0.62, 1.0) for i in range(100)])
    s.add_obs([("live", f"l{i}", "t", i, 0.62, 0.0) for i in range(30)])
    c = Calibrator(s, weight=0.3, prior_strength=0)
    # 加权：历史 100×0.3=30 个"有效样本"兑现，实时 30 个没兑现 → 50%
    assert c.prob(0.62) == pytest.approx(0.5)
    row = c.table()[0]
    assert row[1] == 100 and row[2] == 30 and row[4] == pytest.approx(0.5)
    # 没有数据的区间：等于市场价
    assert Calibrator(s, 0.3).prob(0.2) == pytest.approx(0.2)


def test_equity_curve_and_sparkline(setup):
    from pmbot.reporting import equity_stats, sparkline
    cfg, pf = setup
    for mtm in (0, 0, 0):
        pf.record_equity(mtm)
    pid = pf.open_position(strategy="A1", event_id="e", slug="", title="", legs=[], shares=10, cost=100,
                           expected_payout=10)
    pf.record_equity(90)      # 持仓按市值只值 90 → 权益 1790
    curve = pf.equity_curve()
    st = equity_stats(curve, 1800)
    assert st["equity"] == pytest.approx(1790) and st["max_drawdown"] == pytest.approx(10 / 1800)
    assert len(sparkline([e for _, e in curve])) == 4


def test_repeated_logs_are_throttled(caplog, tmp_path):
    import logging

    from pmbot.config import Settings
    from pmbot.engine import Engine
    eng = Engine.__new__(Engine)
    eng._said = {}
    with caplog.at_level(logging.INFO, logger="pmbot"):
        for _ in range(5):
            eng._say(("A1", "e1", "why"), "缩量", "   未执行：%s", "缩量")
        eng._say(("A1", "e1", "why"), "别的原因", "   未执行：%s", "别的原因")
    msgs = [r.getMessage() for r in caplog.records]
    assert msgs.count("   未执行：缩量") == 1 and "   未执行：别的原因" in msgs


def test_load_negrisk_events_streams_pages_and_keeps_only_negrisk():
    from pmbot.data import gamma

    pages = [
        {"events": [{"id": "1", "negRisk": True, "markets": []}, {"id": "2", "markets": []}], "next_cursor": "c1"},
        {"events": [{"id": "3", "enableNegRisk": True, "markets": []}], "next_cursor": None},
    ]

    class FakeHttp:
        def __init__(self):
            self.calls = 0

        def get(self, url, params=None):
            self.calls += 1
            return pages[self.calls - 1]

    h = FakeHttp()
    evs, total = gamma.load_negrisk_events(h)
    assert total == 3 and h.calls == 2
    assert [e.event_id for e in evs] == ["1", "3"]



def _engine(tmp_path, run=None, config_path=None):
    from pmbot.config import RunCfg
    from pmbot.engine import Engine
    cfg = Settings(mode="paper", db_path=tmp_path / "t.db", history_db_path=tmp_path / "h.db",
                   run=run or RunCfg(), config_path=config_path)
    return Engine(cfg, trader=FakeTrader({}), combos=False)


def test_default_switches_scan_paper_and_shadow_together(tmp_path):
    from pmbot.execution.traders import PaperTrader
    eng = _engine(tmp_path)
    assert eng.flags.scan
    assert [a.name for a in eng.active_accounts] == ["paper", "shadow"]
    shadow = eng.accounts[1]
    assert isinstance(shadow.trader, PaperTrader) and shadow.trader is not eng.trader
    assert shadow.pf.bankroll == 1500 and eng.accounts[0].pf.bankroll == 1800
    assert eng.describe() == "扫描 + 模拟盘 + 影子盘"


def test_switching_paper_off_keeps_account_for_exits(tmp_path):
    from pmbot.config import RunCfg
    eng = _engine(tmp_path, RunCfg(paper=False))
    assert [a.name for a in eng.accounts] == ["paper", "shadow"]      # 账户还在（已有持仓照常管理）
    assert [a.name for a in eng.active_accounts] == ["shadow"]        # 只是不再开新仓


def test_switches_reload_while_running(tmp_path):
    import os
    cfgfile = tmp_path / "settings.yaml"
    cfgfile.write_text("run:\n  scan: true\n  paper: true\n  shadow: true\n", encoding="utf-8")
    eng = _engine(tmp_path, config_path=cfgfile)
    cfgfile.write_text("run:\n  scan: false\n  paper: false\n  shadow: true\n", encoding="utf-8")
    os.utime(cfgfile, (eng._flags_mtime + 5, eng._flags_mtime + 5))
    eng._reload_flags()
    assert not eng.flags.scan and [a.name for a in eng.active_accounts] == ["shadow"]


def test_scan_switch_controls_recording(tmp_path, monkeypatch):
    import pmbot.engine as E
    from pmbot.config import RunCfg
    monkeypatch.setattr(E, "fetch_books", lambda *a, **k: {})
    n = lambda eng: eng.ledger.db.execute("SELECT COUNT(*) FROM scans").fetchone()[0]
    on = _engine(tmp_path / "a", RunCfg(scan=True)) if (tmp_path / "a").mkdir() is None else None
    on._tick(None, 0.0)
    assert n(on) == 1
    off = _engine(tmp_path / "b", RunCfg(scan=False)) if (tmp_path / "b").mkdir() is None else None
    off._tick(None, 0.0)
    assert n(off) == 0


def test_parse_run_keeps_old_configs_working():
    from pmbot.config import parse_run
    assert parse_run({"mode": "scan"}).paper is False
    assert parse_run({"mode": "paper"}).paper is True
    assert parse_run({"scan": {"shadow_enabled": False}}).shadow is False
    assert parse_run({}).scan is True
    assert parse_run({"mode": "scan", "run": {"paper": True}}).paper is True


# ---------------------------------------------------------------- 算法改进
def test_hardest_leg_bought_first_and_failure_costs_nothing(setup):
    from pmbot.execution.executor import hardest_leg
    cfg, pf = setup
    ev = _ev()
    books = {f"y{i}": _book(f"y{i}", asks=[(0.3, 100)], bids=[(0.29, 100)]) for i in range(3)}
    books["y2"] = _book("y2", asks=[(0.3, 30)], bids=[(0.29, 100)])          # y2 最薄
    opp = evaluate_event(ev, books, cfg.strategy_a)[0]
    orders = [OrderReq(f"y{i}", "BUY", 0.3, opp.shares, F0, "FOK") for i in range(3)]
    assert hardest_leg(orders, books) == 2
    tr = FakeTrader(books, fail_tokens={"y2"})
    res = Executor(cfg, tr, pf).execute_a1(ev, opp, opp.capital, books=books)
    assert not res.ok and "无损失" in res.message
    assert [c[1] for c in tr.calls] == ["y2"]                  # 只试了最难的那条腿，其余没买
    assert pf.open_positions() == [] and pf.cash() == pytest.approx(1800)
    assert pf.last_failure_ts("e1") > 0                         # 记成一次失败（触发冷却）


def test_residual_is_completed_into_a_full_set(setup):
    cfg, pf = setup
    ev = _ev()
    books = {f"y{i}": _book(f"y{i}", asks=[(0.3, 100)], bids=[]) for i in range(3)}
    opp = evaluate_event(ev, books, cfg.strategy_a)[0]
    Executor(cfg, FakeTrader(books, fail_tokens={"y2"}), pf).execute_a1(ev, opp, opp.capital)
    [r] = pf.open_positions("RESIDUAL")
    assert [m["token"] for m in r.meta["missing"]] == ["y2"]
    em = ExitManager(cfg, FakeTrader(books), pf, http=object(), fee_lookup=lambda t: F0)
    msg = em._residual(r)
    assert "补齐" in msg
    [a1] = pf.open_positions("A1")
    assert len(a1.legs) == 3 and a1.expected_payout == pytest.approx(100) and a1.cost == pytest.approx(90)
    assert pf.open_positions("RESIDUAL") == []


def test_residual_held_to_settlement_instead_of_dumped(setup):
    cfg, pf = setup
    ev = _ev()
    books = {f"y{i}": _book(f"y{i}", asks=[(0.3, 100)], bids=[]) for i in range(3)}
    opp = evaluate_event(ev, books, cfg.strategy_a)[0]
    small = cfg.strategy_a.__class__(min_profit_usd=0.1, max_usd_per_opp=15)
    cfg = replace(cfg, strategy_a=small)
    opp = evaluate_event(ev, books, cfg.strategy_a)[0]
    Executor(cfg, FakeTrader(books, fail_tokens={"y2"}), pf).execute_a1(ev, opp, opp.capital)
    [r] = pf.open_positions("RESIDUAL")
    pf.db.execute("UPDATE positions SET opened_ts=? WHERE id=?", (time.time() - 3600, r.id))
    no_y2 = {k: v for k, v in books.items() if k != "y2"}         # 缺腿补不了
    em = ExitManager(cfg, FakeTrader(no_y2), pf, http=object())
    [r] = pf.open_positions("RESIDUAL")
    assert "持有到结算" in em._residual(r)
    [r] = pf.open_positions("RESIDUAL")
    assert r.meta["hold"] is True and em._residual(r) is None     # 之后不再甩卖


def test_failed_event_cooldown_and_per_event_cap(setup):
    cfg, pf = setup
    rm = RiskManager(cfg, pf)
    pf.record_execution(strategy="A1", event_id="bad", ok=False, rolled_back=True)
    pf.db.execute("UPDATE executions SET ts=? WHERE event_id='bad'", (time.time() - 3600,))
    pf.db.commit()
    assert "失败过" in rm.check(strategy="A1", event_id="bad", capital=10).reason
    for _ in range(cfg.risk.max_open_per_event):
        pf.open_position(strategy="A1", event_id="full", slug="", title="", legs=[], shares=1, cost=1,
                         expected_payout=1)
    assert "已持有" in rm.check(strategy="A1", event_id="full", capital=10).reason


def test_unwind_gate_blocks_thin_wide_spread_sets(tmp_path):
    from pmbot.config import StrategyACfg
    eng = _engine(tmp_path)
    ev = _ev()
    sa = StrategyACfg(min_profit_usd=0.1)
    wide = {f"y{i}": _book(f"y{i}", asks=[(0.32, 100)], bids=[(0.02, 100)]) for i in range(3)}
    tight = {f"y{i}": _book(f"y{i}", asks=[(0.32, 100)], bids=[(0.31, 100)]) for i in range(3)}
    acct = eng.accounts[0]
    o = evaluate_event(ev, wide, sa)[0]
    assert "腿不全的期望损失" in eng._unwind_gate(acct, ev, o, wide, o.capital)
    assert eng._unwind_gate(acct, ev, evaluate_event(ev, tight, sa)[0], tight, o.capital) is None


def test_stale_round_does_not_trade(tmp_path, monkeypatch):
    import pmbot.engine as E
    from pmbot.config import ScanCfg
    eng = _engine(tmp_path)
    eng.cfg = replace(eng.cfg, scan=ScanCfg(stale_round_sec=-1))   # 任何一轮都算过时
    ev = _ev()
    books = {f"y{i}": _book(f"y{i}", asks=[(0.3, 100)]) for i in range(3)}
    eng.events = [ev]
    monkeypatch.setattr(E, "fetch_books", lambda *a, **k: books)
    called = []
    monkeypatch.setattr(eng, "_execute_for", lambda *a, **k: called.append(a))
    eng._tick(None, 0.0)
    assert called == []


def test_rollback_breaker_releases_after_window(setup):
    cfg, pf = setup
    rm = RiskManager(cfg, pf)
    for _ in range(5):
        pf.record_execution(strategy="A1", event_id="z", ok=False, rolled_back=True)
    pf.db.commit()
    assert "回滚率" in rm.check(strategy="A1", event_id="new", capital=10).reason
    pf.db.execute("UPDATE executions SET ts=?", (time.time() - 2 * 86400,))
    pf.db.commit()
    assert rm.check(strategy="A1", event_id="new", capital=10).ok


# ---------------------------------------------------------------- 按论文结论的微调
def test_hurdle_rises_as_capital_fills_up(setup):
    from pmbot.risk import yield_hurdle
    cfg, pf = setup
    cap = cfg.risk.max_total_exposure_pct * pf.bankroll
    assert yield_hurdle(cfg, pf) == pytest.approx(0.15)
    kw = dict(strategy="A1", slug="", title="", legs=[], shares=1, expected_payout=1)
    pf.open_position(event_id="a", cost=cap * 0.5, **kw)
    assert yield_hurdle(cfg, pf) == pytest.approx(0.15)
    pf.open_position(event_id="b", cost=cap * 0.25, **kw)
    assert yield_hurdle(cfg, pf) == pytest.approx(0.325)
    pf.open_position(event_id="c", cost=cap * 0.25, **kw)
    assert yield_hurdle(cfg, pf) == pytest.approx(0.50)


def test_worth_locking_subtracts_tail_probability(tmp_path):
    eng = _engine(tmp_path)
    ev = _ev()
    books = {f"y{i}": _book(f"y{i}", asks=[(0.327, 100)]) for i in range(3)}      # 成本 0.981，利润约 1.94%
    sa = StrategyACfg(min_profit_usd=0.1)
    o = evaluate_event(ev, books, sa)[0]
    o.hours_to_end = 8760 * o.profit_pct / 0.155                                  # 不扣尾部风险时年化 15.5%
    assert not eng._worth_locking(eng.accounts[0], o, sa)
    assert eng._worth_locking(eng.accounts[0], o, replace(sa, tail_loss_prob=0.0))


def test_network_failure_is_not_recorded_as_zero_equity(setup):
    cfg, pf = setup
    pf.open_position(strategy="A1", event_id="e1", slug="", title="", shares=100, cost=600, expected_payout=700,
                     legs=[PosLeg("y0", "o0", 100, 0.3, "", "")])

    class Down(FakeTrader):
        def books(self, tokens, strict=False):
            if strict:
                raise RuntimeError("断网")
            return {}

    ExitManager(cfg, Down({}), pf, http=object()).run_once()
    assert pf.equity_curve() == []
    pf.record_equity(0.0)                       # 旧版本留下的假点：保留在库里，但读取时跳过
    assert pf.equity_curve() == []
    pf.record_equity(590.0)
    assert [round(e) for _, e in pf.equity_curve()] == [1790]


def test_fetch_books_strict_raises_on_failed_batch():
    from pmbot.data.books import fetch_books

    class Bad:
        def post(self, *a, **k):
            raise RuntimeError("SSL EOF")

    assert fetch_books(Bad(), ["a"]) == {}
    with pytest.raises(RuntimeError):
        fetch_books(Bad(), ["a"], strict=True)


def _recycle_case(setup, *, bid, hours, filler):
    cfg, pf = setup
    cap = cfg.risk.max_total_exposure_pct * pf.bankroll
    legs = [PosLeg(f"y{i}", f"o{i}", 100, 0.32, "", "") for i in range(3)]
    pf.open_position(strategy="A1", event_id="e1", slug="", title="", legs=legs, shares=100, cost=96,
                     expected_payout=100)
    pf.open_position(strategy="A1", event_id="x", slug="", title="", legs=[], shares=1, cost=cap * filler,
                     expected_payout=1)
    books = {f"y{i}": _book(f"y{i}", bids=[(bid, 200)]) for i in range(3)}
    em = ExitManager(cfg, FakeTrader(books), pf, http=object(), fee_lookup=lambda t: F0,
                     hours_lookup=lambda e: hours)
    return em._a1_take_profit(pf.open_positions("A1")[0])


def test_recycles_low_yield_set_only_when_capital_is_tight(setup):
    # 能卖 97.5（成本 96）；再拿 100 天只多赚 2.5 → 年化约 9%
    assert _recycle_case(setup, bid=0.325, hours=2400, filler=0.2) is None          # 资金宽松：继续持有


def test_recycles_low_yield_set_when_tight(setup):
    assert "换仓离场" in _recycle_case(setup, bid=0.325, hours=2400, filler=0.85)


def test_does_not_recycle_at_a_loss_or_when_settlement_is_near(setup):
    assert _recycle_case(setup, bid=0.31, hours=2400, filler=0.85) is None           # 卖了会亏


def test_does_not_recycle_high_forward_yield(setup):
    assert _recycle_case(setup, bid=0.325, hours=240, filler=0.85) is None           # 10 天后结算，年化 90%+


def test_large_residual_is_held_not_dumped(setup):
    """残留金额再大也不按买一价甩卖：甩卖会把策略的期望变成负数。"""
    cfg, pf = setup
    legs = [PosLeg(f"y{i}", f"o{i}", 300, 0.30, "", "") for i in range(2)]
    pf.open_position(strategy="RESIDUAL", event_id="e1", slug="", title="", legs=legs, shares=0, cost=180,
                     expected_payout=0, meta={"from": "A1"})
    pf.db.execute("UPDATE positions SET opened_ts=?", (time.time() - 3600,))
    tr = FakeTrader({f"y{i}": _book(f"y{i}", bids=[(0.10, 1000)]) for i in range(2)})
    em = ExitManager(cfg, tr, pf, http=object())
    assert "持有到结算" in em._residual(pf.open_positions("RESIDUAL")[0])
    assert em._residual(pf.open_positions("RESIDUAL")[0]) is None and tr.calls == []


def test_changing_bankroll_keeps_profit_and_drawdown_honest(tmp_path):
    from pmbot.kline import equity_points, ro_connect
    from pmbot.reporting import equity_stats
    p = Portfolio(tmp_path / "t.db", "paper", 1800)
    pid = p.open_position(strategy="A1", event_id="e", slug="", title="", legs=[], shares=1, cost=100, expected_payout=110)
    p.close_position(pid, proceeds=80, status="closed", reason="t")      # 亏 20
    p.record_equity(0.0)
    p.db.execute("DELETE FROM capital")                                  # 旧版本的库没有本金记录
    p.db.commit()
    p.db.close()

    q = Portfolio(tmp_path / "t.db", "paper", 2427)                      # 加本金后重新打开
    assert q.cash() == pytest.approx(2427 - 20)
    q.record_equity(0.0)
    curve = q.equity_curve()
    assert [e for _, e in curve] == pytest.approx([2407, 2407])          # 加的钱不算盈利
    assert equity_stats(curve, 2427)["max_drawdown"] == pytest.approx(20 / 2427)
    assert [e for _, e in equity_points(ro_connect(tmp_path / "t.db"), "paper")] == pytest.approx([2407, 2407])
    Portfolio(tmp_path / "t.db", "paper", 2427)                          # 本金没变就不重复记
    assert q.db.execute("SELECT COUNT(*) FROM capital").fetchone()[0] == 2


def test_stop_request_works_during_first_fetch(tmp_path, monkeypatch):
    """回归：首次拉取事件列表的一两分钟里，pmbot stop 曾经不起作用。"""
    import pmbot.config as C
    monkeypatch.setattr(C, "ROOT", tmp_path)
    eng = _engine(tmp_path)
    monkeypatch.setattr(eng, "_refresher", lambda: None)          # 事件列表一直没拉回来
    monkeypatch.setattr(eng, "_do_backup", lambda *a, **k: None)
    monkeypatch.setattr(eng.refreshed, "wait", lambda s: (eng.cfg.stop_request.write_text("stop"), False)[1])
    t0 = time.time()
    eng._run()
    assert time.time() - t0 < 5 and not eng.cfg.stop_request.exists()
