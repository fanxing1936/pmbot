"""主引擎：扫描 → 风控 → 执行 → 离场，三种模式共用。

- scan ：只扫描记录，不下单
- paper：按真实盘口模拟成交，独立的模拟账本
- live ：真实下单（需要三重确认：配置 mode: live + 命令行 --i-understand-live + .env 私钥）
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone

from .alerts import Alerter
from .config import Settings
from .data.books import fetch_books
from .data.gamma import load_negrisk_events
from .execution.executor import Executor
from .exits import ExitManager
from .history.store import HistoryStore
from .http import Http
from .ledger import Ledger
from .portfolio import Portfolio
from .pricing.fees import FeeSchedule
from .risk import RiskManager
from .strategies.negrisk_arb import _legs, evaluate_event

log = logging.getLogger("pmbot")
EDGE_SNAPSHOT_SEC = 300


QUIET_SEC = 300


def release_memory() -> None:
    """回收垃圾，并在 Linux 上把空闲内存还给系统（长期运行的 VPS 上很重要）。"""
    import gc
    gc.collect()
    try:
        import ctypes
        import sys
        if sys.platform.startswith("linux"):
            ctypes.CDLL("libc.so.6").malloc_trim(0)
    except Exception:  # noqa: BLE001
        pass


def top_unit_edges(ev, books) -> tuple[float | None, float | None]:
    """最优一档上每套的边际优势（含费）。正数 = 有利可图。"""
    out = []
    for side in ("buy", "sell"):
        legs = _legs(ev, books, side)
        if not legs:
            out.append(None)
            continue
        prices = [lg.levels[0][0] for lg in legs]
        fee = sum(lg.fees.per_share(p) for lg, p in zip(legs, prices))
        out.append(1.0 - sum(prices) - fee if side == "buy" else sum(prices) - fee - 1.0)
    return out[0], out[1]


def make_trader(cfg: Settings):
    if cfg.mode == "live":
        from .execution.traders import LiveTrader
        return LiveTrader()
    from .execution.traders import PaperTrader
    return PaperTrader(account="shadow" if cfg.mode == "scan" else cfg.mode)


@dataclass
class Account:
    """一个账户 = 一套独立的下单器 + 账本 + 风控。一个引擎可以同时带几个账户，共用同一次扫描。"""
    name: str            # shadow / paper / live
    bankroll: float
    trader: object
    pf: Portfolio
    risk: RiskManager
    executor: object = None


class Engine:
    def __init__(self, cfg: Settings, *, live_confirmed: bool = False, once: bool = False,
                 combos: bool | None = None, trader=None):
        if cfg.mode == "live" and not live_confirmed:
            raise RuntimeError("实盘模式需要命令行参数 --i-understand-live")
        self.cfg = cfg
        self.once = once
        self.stop = threading.Event()
        self._said: dict = {}   # 日志去重：同一事件同一条消息，QUIET_SEC 内只记一次
        self.http = Http()
        self.ledger = Ledger(cfg.db_path)
        self.alert = Alerter(cfg.alerts.telegram)
        # scan 模式下的"影子模拟盘"：按扫到的机会用模拟资金买卖，单独记在 shadow 账本里
        self.shadow = cfg.mode == "scan" and cfg.scan.shadow_enabled
        self.trading = cfg.mode in ("paper", "live") or self.shadow
        self.trader = trader or (make_trader(cfg) if self.trading else None)
        self.account = "shadow" if self.shadow else cfg.mode
        self.bankroll = cfg.scan.shadow_bankroll_usd if self.shadow else cfg.bankroll_usd
        self.pf = Portfolio(cfg.db_path, self.account if self.trading else "paper", self.bankroll)
        self.risk = RiskManager(cfg, self.pf)
        self.accounts: list[Account] = []
        if self.trading:
            self.accounts.append(Account(self.account, self.bankroll, self.trader, self.pf, self.risk))
        # 模拟盘 / 实盘运行时，影子盘也跟着跑（共用扫描，单独记账，只模拟成交，永远不会真实下单）
        if cfg.mode in ("paper", "live") and cfg.scan.shadow_enabled:
            from .execution.traders import PaperTrader
            spf = Portfolio(cfg.db_path, "shadow", cfg.scan.shadow_bankroll_usd)
            self.accounts.append(Account("shadow", cfg.scan.shadow_bankroll_usd, PaperTrader(account="shadow"), spf,
                                         RiskManager(cfg, spf)))
        self.events: list = []
        self.fee_by_token: dict[str, FeeSchedule] = {}
        self.refreshed = threading.Event()
        self.run_combos = cfg.combos.enabled if combos is None else combos

    # ---------------------------------------------------------------- 线程
    def _refresher(self) -> None:
        h = Http()
        while not self.stop.is_set():
            try:
                evs, total = load_negrisk_events(h)
                self.events = evs
                self.fee_by_token = {o.yes_token: o.fees for e in evs for o in e.outcomes}
                log.info("事件刷新：活跃 %d，negRisk %d（增强型 %d，不可交易 %d）", total, len(evs),
                         sum(e.augmented for e in evs), sum(bool(e.skip_reason) for e in evs))
                self.refreshed.set()
                release_memory()
            except RuntimeError as e:
                log.error("事件列表拉取失败：%s", e)
            self.stop.wait(self.cfg.scan.events_refresh_sec)

    def _exits_loop(self, acct: "Account | None" = None) -> None:
        acct = acct or self.accounts[0]
        pf = Portfolio(self.cfg.db_path, acct.name, acct.bankroll)   # 每个线程独立的数据库连接
        em = ExitManager(self.cfg, acct.trader, pf,
                         fee_lookup=lambda t: self.fee_by_token.get(t, FeeSchedule(rate=0.05)))
        while not self.stop.is_set():
            for m in em.run_once():
                self.alert(m)
            self.stop.wait(self.cfg.exits.check_interval_sec)

    def _combos_loop(self) -> None:
        from .strategies.combos import ComboEngine, resolve_live_observations

        pf = Portfolio(self.cfg.db_path, self.pf.mode, self.bankroll)
        store = HistoryStore(self.cfg.history_db_path)
        secure = getattr(self.trader, "client", None)
        if secure is None and self.cfg.mode in ("paper", "scan"):
            secure = _paper_quote_client()
        ce = ComboEngine(self.cfg, pf, RiskManager(self.cfg, pf), store, secure_client=secure, alert=self.alert)
        last_mkts = last_resolve = 0.0
        while not self.stop.is_set():
            try:
                now = time.time()
                if now - last_mkts > 600:
                    log.info("组合可选腿：%d 个", ce.refresh_markets())
                    last_mkts = now
                if now - last_resolve > 3600:
                    n = resolve_live_observations(store)
                    if n:
                        log.info("实时校准样本回填结果：%d 个市场", n)
                    last_resolve = now
                m = ce.step()
                if m:
                    self.alert(m)
                for m in ce.manage_positions():
                    self.alert(m)
            except Exception as e:  # noqa: BLE001 组合模块出错不影响主策略
                log.warning("组合模块出错：%s", e)
            self.stop.wait(60 / max(1, self.cfg.combos.max_quotes_per_min))

    # ---------------------------------------------------------------- 主循环
    def _backup_loop(self) -> None:
        from .backup import Backup
        bk = Backup(self.cfg)
        while not self.stop.wait(self.cfg.backup.interval_hours * 3600):
            self._do_backup(bk, "定时")

    def _do_backup(self, bk=None, reason: str = "退出") -> None:
        if not (self.cfg.backup.enabled and self.cfg.backup.repo):
            return
        from .backup import Backup
        try:
            self.alert((bk or Backup(self.cfg)).run(reason))
        except Exception as e:  # noqa: BLE001 备份失败不影响交易
            log.warning("备份失败：%s", e)

    def _execute_for(self, acct: Account, o, ev, books, sa, now_dt) -> None:
        tag = acct.name
        d = acct.risk.check(strategy=o.strategy, event_id=o.event_id, capital=o.capital)
        if not d.ok:
            self._say((tag, o.strategy, o.event_id, "why"), d.reason, "   [%s] 风控拦截：%s", tag, d.reason)
            return
        consumed = getattr(acct.trader, "consumed", None)
        if consumed is not None:
            # 模拟盘：扣掉本账户之前已经“吃掉”的挂单后重新评估，避免同一档挂单被重复买到
            again = [x for x in evaluate_event(ev, consumed.apply_all(books), sa, now_dt)
                     if x.strategy == o.strategy]
            if not again:
                self._say((tag, o.strategy, o.event_id, "why"), "consumed",
                          "   [%s] 这几档挂单已被本账户吃掉（直到它们从盘口消失前不重复计入）", tag)
                return
            o = again[0]
        res = acct.executor.execute_a1(ev, o, d.max_capital) if o.strategy == "A1"             else acct.executor.execute_a3(ev, o, d.max_capital)
        if res.ok or res.position_id:
            self.alert(f"[{tag}] {res.message}")
        else:
            self._say((tag, o.strategy, o.event_id, "why"), res.message, "   [%s] 未执行：%s", tag, res.message)

    def _say(self, key, sig: str, msg: str, *args) -> None:
        """同一个机会每轮都会被扫到；内容不变时 QUIET_SEC 秒内只记一次日志，避免刷屏。"""
        now = time.time()
        last = self._said.get(key)
        if last and last[0] == sig and now - last[1] < QUIET_SEC:
            return
        self._said[key] = (sig, now)
        log.info(msg, *args)

    def _install_signals(self) -> None:
        """systemd stop（SIGTERM）、Windows 关闭控制台（SIGBREAK）都走正常退出流程，确保会备份。"""
        import signal
        if threading.current_thread() is not threading.main_thread():
            return
        for name in ("SIGTERM", "SIGBREAK"):
            if hasattr(signal, name):
                signal.signal(getattr(signal, name), lambda *_: self.stop.set())

    def run(self) -> None:
        if self.once:
            return self._run()
        from .procs import RunLock
        with RunLock(self.cfg.mode):
            self._run()

    def _run(self) -> None:
        log.info("启动：模式 %s，资金基准 $%.0f，数据库 %s", self.cfg.mode, self.bankroll, self.cfg.db_path)
        for a in self.accounts:
            if a.name == "shadow":
                log.info("影子模拟盘已开启：用 $%.0f 模拟资金按扫到的机会买卖（账本 shadow，不影响 paper/live）",
                         a.bankroll)
        if self.cfg.backup.enabled and not self.cfg.backup.repo:
            log.warning("还没有设置数据备份仓库，数据只保存在本机。运行 pmbot backup init 开启自动备份")
        self._install_signals()
        self.cfg.stop_request.unlink(missing_ok=True)
        threading.Thread(target=self._refresher, daemon=True, name="events").start()
        if not self.once and self.cfg.backup.enabled and self.cfg.backup.repo:
            threading.Thread(target=self._backup_loop, daemon=True, name="backup").start()
        try:
            log.info("首次拉取事件列表中（约 1–2 分钟）……")
            while not self.refreshed.wait(1):
                if self.stop.is_set():
                    return
            if self.trading and not self.once:
                for a in self.accounts:
                    threading.Thread(target=self._exits_loop, args=(a,), daemon=True,
                                     name=f"exits-{a.name}").start()
                if self.run_combos:
                    threading.Thread(target=self._combos_loop, daemon=True, name="combos").start()
            for a in self.accounts:
                a.executor = Executor(self.cfg, a.trader, a.pf)
            executor = self.accounts[0].executor if self.accounts else None
            last_edges = 0.0
            while not self.stop.is_set():
                if self.cfg.stop_request.exists():
                    log.info("收到 pmbot stop 请求，正在退出")
                    self.cfg.stop_request.unlink(missing_ok=True)
                    break
                try:
                    last_edges = self._tick(executor, last_edges)
                except Exception as e:  # noqa: BLE001 单轮出错不让程序退出，下一轮重试
                    log.exception("本轮扫描出错：%s", e)
                if self.once:
                    break
                self.stop.wait(self.cfg.scan.interval_sec)
        finally:
            self.stop.set()
            if self.cfg.mode == "live" and hasattr(self.trader, "cancel_all"):
                try:
                    self.trader.cancel_all()
                except Exception as e:  # noqa: BLE001
                    log.warning("退出时撤单失败：%s", e)
            self.ledger.close()
            if self.cfg.backup.on_exit and not self.once:
                log.info("退出前备份数据……")
                self._do_backup(reason="退出")
            log.info("已停止")

    def _tick(self, executor, last_edges: float) -> float:
        t0 = time.time()
        sa = self.cfg.strategy_a
        events = self.events
        eligible = [e for e in events if not e.skip_reason and not (sa.exclude_augmented and e.augmented)]
        by_id = {e.event_id: e for e in eligible}
        books = fetch_books(self.http, [o.yes_token for e in eligible for o in e.outcomes],
                            chunk=self.cfg.scan.books_chunk, workers=self.cfg.scan.workers)
        now_dt = datetime.now(timezone.utc)
        opps = [o for e in eligible for o in evaluate_event(e, books, sa, now_dt) if o.strategy in sa.enabled]
        ts = time.time()
        scan_id = self.ledger.record_scan(
            ts=ts, duration_ms=(ts - t0) * 1000, n_negrisk=len(events), n_eligible=len(eligible),
            n_augmented=sum(e.augmented for e in events), n_skipped=sum(bool(e.skip_reason) for e in events),
            n_books=len(books), n_opps=len(opps))
        self.ledger.record_opps(scan_id, ts, opps)
        self.ledger.update_episodes(ts, opps)
        if ts - last_edges >= EDGE_SNAPSHOT_SEC:
            self.ledger.record_edges(ts, [(e.event_id, e.slug, len(e.outcomes), *top_unit_edges(e, books))
                                          for e in eligible])
            last_edges = ts
        self.ledger.commit()

        for o in sorted(opps, key=lambda x: -x.profit):
            self._say((o.strategy, o.event_id, "opp"), f"{o.shares:.0f}|{o.profit:.1f}",
                      "[%s] %s | %d 条腿 | %.1f 股 | 投入 $%.2f → 利润 $%.2f (%.2f%%)%s", o.strategy, o.title[:50],
                      o.n_legs, o.shares, o.capital, o.profit, o.profit_pct * 100,
                      f" | 年化 {o.annualized * 100:.0f}%" if o.annualized else "")
            if not executor:
                continue
            for acct in self.accounts:
                self._execute_for(acct, o, by_id[o.event_id], books, sa, now_dt)
        log.info("第 %d 轮：可评估事件 %d，盘口 %d，机会 %d，用时 %.1fs", scan_id, len(eligible), len(books),
                 len(opps), ts - t0)
        return last_edges


def _paper_quote_client():
    """模拟盘也可以用真实询价（只询价，成交是模拟的），前提是 .env 里有 Builder API Key + 私钥。"""
    import os

    from .config import load_env as load_dotenv

    load_dotenv()
    if not (os.environ.get("PM_BUILDER_API_KEY") and os.environ.get("PM_PRIVATE_KEY")):
        return None
    try:
        from .execution.traders import LiveTrader
        return LiveTrader().client
    except Exception as e:  # noqa: BLE001
        log.warning("创建询价客户端失败：%s", e)
        return None
