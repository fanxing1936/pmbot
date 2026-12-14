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
from pmbot.portfolio import Portfolio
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

    def books(self, tokens):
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
