"""报表：扫描统计、持仓、组合询价、历史校准。输出用 rich 表格。"""
from __future__ import annotations

import sqlite3
import statistics
import time
from datetime import datetime

from rich.console import Console
from rich.table import Table

from .config import Settings
from .history.store import Calibrator, HistoryStore
from .portfolio import Portfolio


def _ts(t: float | None) -> str:
    return datetime.fromtimestamp(t).strftime("%m-%d %H:%M") if t else "-"


def scan_report(cfg: Settings, con: Console, hours: float = 24) -> None:
    if not cfg.db_path.exists():
        con.print("[yellow]还没有扫描数据[/]")
        return
    db = sqlite3.connect(cfg.db_path)
    since = time.time() - hours * 3600
    n, avg_ms, elig = db.execute("SELECT COUNT(*), AVG(duration_ms), AVG(n_eligible) FROM scans WHERE ts>=?",
                                 (since,)).fetchone()
    con.rule(f"扫描统计（最近 {hours:g} 小时）")
    con.print(f"扫描轮数 [bold]{n}[/]，平均每轮 {(avg_ms or 0) / 1000:.1f}s，平均可评估事件 {elig or 0:.0f}")
    for strat in ("A1", "A3"):
        eps = db.execute("SELECT last_seen-first_seen, scans_seen, max_profit, max_profit_pct, slug FROM episodes "
                         "WHERE strategy=? AND last_seen>=?", (strat, since)).fetchall()
        t = Table(title=f"{strat} 机会段：{len(eps)}", show_lines=False)
        for c in ("最大利润", "收益率", "持续", "事件"):
            t.add_column(c)
        if eps:
            durs = [e[0] for e in eps]
            con.print(f"[{strat}] 持续时间中位 {statistics.median(durs):.0f}s / 最长 {max(durs):.0f}s；"
                      f"只出现一轮的占 {sum(e[1] == 1 for e in eps) / len(eps):.0%}；"
                      f"每段最大利润合计 ${sum(e[2] for e in eps):.2f}")
            for d, s, p, pp, slug in sorted(eps, key=lambda e: -e[2])[:10]:
                t.add_row(f"${p:.2f}", f"{pp * 100:.2f}%", f"{d:.0f}s", slug[:60])
        con.print(t)
    rows = db.execute("SELECT a1_unit_edge, a3_unit_edge FROM edge_snapshots WHERE ts>=?", (since,)).fetchall()
    for name, i in (("A1", 0), ("A3", 1)):
        v = sorted(r[i] for r in rows if r[i] is not None)
        if v:
            q = lambda p: v[min(len(v) - 1, int(p * len(v)))]  # noqa: E731
            con.print(f"[{name}] 最优一档每套边际（含费，正=有利）：中位 {q(.5):+.4f}，90分位 {q(.9):+.4f}，"
                      f"最大 {v[-1]:+.4f}；>0 占 {sum(x > 0 for x in v) / len(v):.1%}")


ACCOUNT_NAMES = {"shadow": "影子模拟盘（扫描阶段）", "paper": "模拟盘", "live": "实盘"}
SPARK = "▁▂▃▄▅▆▇█"


def sparkline(values: list[float], width: int = 60) -> str:
    if not values:
        return ""
    if len(values) > width:   # 均匀抽样到 width 个点
        values = [values[int(i * len(values) / width)] for i in range(width)]
    lo, hi = min(values), max(values)
    if hi - lo < 1e-9:
        return SPARK[3] * len(values)
    return "".join(SPARK[int((v - lo) / (hi - lo) * (len(SPARK) - 1))] for v in values)


def equity_stats(curve: list[tuple[float, float]], bankroll: float) -> dict:
    eq = [e for _, e in curve]
    peak, mdd = bankroll, 0.0
    for e in eq:
        peak = max(peak, e)
        mdd = max(mdd, (peak - e) / peak if peak else 0)
    return {"equity": eq[-1] if eq else bankroll, "max_drawdown": mdd, "points": len(eq)}


def portfolio_report(cfg: Settings, con: Console, mode: str) -> None:
    bank = cfg.scan.shadow_bankroll_usd if mode == "shadow" else cfg.bankroll_usd
    pf = Portfolio(cfg.db_path, mode, bank)
    s = pf.summary()
    con.rule(f"账户：{ACCOUNT_NAMES.get(mode, mode)}")
    curve = pf.equity_curve()
    st = equity_stats(curve, bank)
    ret = st["equity"] / bank - 1 if bank else 0
    color = "green" if ret >= 0 else "red"
    con.print(f"初始资金 ${bank:.2f} → 当前权益 [bold {color}]${st['equity']:.2f}（{ret:+.2%}）[/]"
              f"   最大回撤 {st['max_drawdown']:.2%}")
    if curve:
        days = (curve[-1][0] - curve[0][0]) / 86400
        con.print(f"[{color}]{sparkline([e for _, e in curve])}[/]")
        con.print(f"[dim]资金曲线：{_ts(curve[0][0])} → {_ts(curve[-1][0])}（{days:.1f} 天，{len(curve)} 个点；"
                  f"权益 = 现金 + 持仓按当前买盘可变现价值）[/]")
    opens = pf.open_positions()
    if opens:
        # A1 整套结算时必兑付 expected_payout；残留/组合没有确定兑付，按成本计
        settle = s["cash"] + sum(p.expected_payout if p.strategy == "A1" else p.cost for p in opens)
        con.print(f"持有到结算的预期权益 ${settle:.2f}（{settle / bank - 1:+.2%}）"
                  f"[dim]  ← 当前权益按买一价估值，含买卖价差，比结算价值保守[/]")
    con.print(f"现金 ${s['cash']:.2f} | 持仓成本 ${s['open_cost']:.2f} "
              f"（{s['open_count']} 笔）| 已实现盈亏 [bold]{s['realized_pnl']:+.2f}[/] | 今日 {s['pnl_today']:+.2f}")
    con.print(f"执行 {s['executions']} 次，回滚 {s['rollbacks']} 次，回滚损失 ${s['rollback_loss']:.2f}")
    t = Table(title="最近持仓")
    for c in ("#", "策略", "状态", "事件", "股数", "成本", "收入", "盈亏", "说明", "开仓", "平仓"):
        t.add_column(c)
    for r in pf.recent(20):
        t.add_row(str(r[0]), r[1], r[2], (r[3] or "")[:36], f"{r[4]:.1f}", f"{r[5]:.2f}",
                  "" if r[6] is None else f"{r[6]:.2f}", "" if r[7] is None else f"{r[7]:+.2f}",
                  (r[8] or "")[:16], _ts(r[9]), _ts(r[10]))
    con.print(t)


def combo_report(cfg: Settings, con: Console, hours: float = 24) -> None:
    if not cfg.db_path.exists():
        return
    db = sqlite3.connect(cfg.db_path)
    try:
        rows = db.execute("SELECT decision, COUNT(*), AVG(edge), AVG(edge_pct) FROM combo_quotes WHERE ts>=? "
                          "GROUP BY decision", (time.time() - hours * 3600,)).fetchall()
    except sqlite3.OperationalError:
        con.print("[yellow]还没有组合询价记录[/]")
        return
    t = Table(title=f"组合询价（最近 {hours:g} 小时）")
    for c in ("结果", "次数", "平均优势", "平均优势%"):
        t.add_column(c)
    for d, n, e, ep in rows:
        t.add_row(d, str(n), "" if e is None else f"{e:+.4f}", "" if ep is None else f"{ep:+.1%}")
    con.print(t)


def history_report(cfg: Settings, con: Console) -> None:
    store = HistoryStore(cfg.history_db_path)
    con.rule("历史 / 实时数据")
    t = Table(title="数据来源")
    for c in ("来源", "价格样本", "已知结果", "negRisk 事件", "全部判 NO", "权重"):
        t.add_column(c)
    for src, d in sorted(store.counts().items()):
        w = "1.0（主动积累）" if src == "live" else f"{cfg.history.weight}（预积累）"
        t.add_row(src, str(d.get("obs", 0)), str(d.get("resolved", 0)), str(d.get("negrisk_events", "")),
                  str(d.get("all_no", "")), w)
    con.print(t)
    cal = Calibrator(store, cfg.history.weight)
    rows = cal.table()
    if rows:
        t = Table(title="价格校准（加权兑现率；历史有效占比 = 历史样本×权重 / 总加权样本）")
        for c in ("价格区间", "历史样本", "实时样本", "加权兑现率", "历史有效占比"):
            t.add_column(c)
        for r in rows:
            t.add_row(r[0], str(r[1]), str(r[2]), f"{r[3]:.1%}", f"{r[4]:.0%}")
        con.print(t)
