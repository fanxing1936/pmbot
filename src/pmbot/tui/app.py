"""pmbot 全屏界面（Textual）。

界面只读数据库，不直接下单；交易由后台引擎完成（运行控制页可以启动 / 停止它）。
"""
from __future__ import annotations

import io
import time
from pathlib import Path

from rich.console import Console, Group
from rich.text import Text
from textual import on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import Screen
from textual.widgets import DataTable, Footer, OptionList, RichLog, Static
from textual.widgets.option_list import Option

from .. import procs
from ..charts import PURPLE, BRIGHT, CYAN, GREEN, MUTED, RED, TEXT, YELLOW, Colors, render_bars, render_candles
from ..config import ROOT, Settings, load_settings
from ..kline import BUCKET_NAMES, BUCKETS, RANGES, candles_for, edge_points, opportunity_times, \
    price_points, radar, to_ohlc
from .data import Reader

ACCOUNTS = [("shadow", "影子模拟盘"), ("paper", "模拟盘"), ("live", "实盘")]
WORDMARK = "P  M  B  O  T"


# ====================================================================== 小工具
def money(v: float) -> str:
    return f"${v:,.2f}"


def signed_color(v: float, colors: Colors) -> str:
    if abs(v) < 1e-9:
        return TEXT
    return colors.up if v > 0 else colors.down


def tile(label: str, value: str, style: str, sub: str = "") -> Text:
    t = Text.assemble((f"{label}\n", MUTED), (value, f"bold {style}"), justify="center")
    if sub:
        t.append(f"\n{sub}", style=MUTED)
    return t


def ago(ts: float | None) -> str:
    if not ts:
        return "—"
    d = time.time() - ts
    if d < 90:
        return f"{d:.0f} 秒前"
    if d < 5400:
        return f"{d / 60:.0f} 分钟前"
    if d < 86400 * 2:
        return f"{d / 3600:.1f} 小时前"
    return f"{d / 86400:.0f} 天前"


def hm(ts: float | None) -> str:
    return time.strftime("%m-%d %H:%M", time.localtime(ts)) if ts else ""


def engine_line() -> Text:
    info = procs.running()
    if info:
        if "scan" in info:
            on = [n for n, k in (("扫描", "scan"), ("实盘", "live"), ("模拟盘", "paper"), ("影子盘", "shadow"))
                  if info.get(k)]
            mode = " + ".join(on) or "全部关闭（空转）"
        else:   # 旧版本引擎
            mode = {"scan": "扫描 + 影子盘", "paper": "扫描 + 模拟盘 + 影子盘",
                    "live": "扫描 + 实盘 + 影子盘"}.get(info.get("mode"), info.get("mode"))
        return Text.assemble(("● ", GREEN), ("引擎运行中  ", f"bold {GREEN}"),
                             (f"{mode} · PID {info['pid']} · 已运行 {ago(info.get('started')).replace('前', '')}",
                              TEXT))
    return Text.assemble(("○ ", MUTED), ("引擎未运行", f"bold {YELLOW}"),
                         ("  ·  在「运行控制」里启动", MUTED))


def chart_width(widget: Static, fallback: int = 100) -> int:
    w = widget.content_size.width or widget.size.width or fallback
    return max(30, w - 2)   # 留出滚动条的位置


def bucket_marks(cs, bucket: int, times: list[float], mark: tuple[str, str]) -> dict[int, tuple[str, str]]:
    """把事件时间（开仓、机会……）对应到所在的那根 K 线。"""
    out: dict[int, tuple[str, str]] = {}
    if not cs or not times:
        return out
    starts = [c.ts for c in cs]
    import bisect
    for t in times:
        i = bisect.bisect_right(starts, t) - 1
        if i >= 0 and t < starts[i] + bucket:
            out[i] = mark
    return out


def render_rich(fn, width: int) -> Text:
    """把原来写给终端的 rich 报表渲染成一段带颜色的文字，放进界面里。"""
    buf = io.StringIO()
    con = Console(file=buf, width=width, force_terminal=True, color_system="truecolor")
    fn(con)
    return Text.from_ansi(buf.getvalue())


# ====================================================================== 首页
class HomeScreen(Screen):
    BINDINGS = [Binding("q", "app.quit", "退出"), Binding("r", "refresh", "刷新")]

    def compose(self) -> ComposeResult:
        with Vertical(id="home"):
            with Vertical(id="home-inner"):
                yield Static(Text(WORDMARK, style=f"bold {BRIGHT}"), id="wordmark")
                yield Static("━" * 25, id="rule")
                yield Static("Polymarket 互斥整套套利 · 组合错价 · 模拟盘 / 实盘", id="tagline")
                yield Static("", id="home-status")
                yield OptionList(
                    Option(Text.assemble(("总览\n", "bold"), ("账户权益 K 线、收益、回撤、持仓", MUTED)), id="dash"),
                    None,
                    Option(Text.assemble(("机会雷达\n", "bold"), ("所有事件离套利还差多少，选中看 K 线", MUTED)),
                           id="radar"),
                    None,
                    Option(Text.assemble(("运行控制\n", "bold"), ("后台启动 / 停止扫描与模拟盘，实时日志", MUTED)),
                           id="run"),
                    None,
                    Option(Text.assemble(("报表\n", "bold"), ("扫描统计、组合询价、历史校准", MUTED)), id="report"),
                    None,
                    Option(Text.assemble(("工具\n", "bold"), ("连接检查、立即备份、紧急停止开关", MUTED)), id="tools"),
                    id="home-menu",
                )
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#home-menu", OptionList).focus()
        self.action_refresh()
        self.set_interval(5, self.action_refresh)

    def action_refresh(self) -> None:
        app: PmbotApp = self.app  # type: ignore[assignment]
        rd, colors = app.reader, app.palette
        acc = rd.account("shadow")
        st = rd.scan_stats(24)
        kill = app.cfg.kill_switch.exists()
        lines = [
            engine_line(),
            Text.assemble(("影子模拟盘  ", MUTED), (money(acc.equity), f"bold {BRIGHT}"), "  ",
                          (f"{acc.ret:+.2%}", f"bold {signed_color(acc.ret, colors)}"),
                          ("   持有到结算 ", MUTED), (f"{acc.settle_ret:+.2%}", signed_color(acc.settle_ret, colors))),
            Text.assemble(("最近扫描  ", MUTED), (ago(st["last"]), TEXT),
                          ("   24 小时机会 ", MUTED), (f"{st['opps']} 次 / {st['opp_events']} 个事件", TEXT)),
            Text.assemble(("数据备份  ", MUTED),
                          (f"github.com/{app.cfg.backup.repo}" if app.cfg.backup.repo else "未设置", TEXT),
                          ("   紧急停止 ", MUTED), ("已打开" if kill else "关闭", f"bold {RED}" if kill else TEXT)),
        ]
        self.query_one("#home-status", Static).update(Group(*lines))

    @on(OptionList.OptionSelected, "#home-menu")
    def _go(self, ev: OptionList.OptionSelected) -> None:
        screens = {"dash": DashboardScreen, "radar": RadarScreen, "run": RunScreen,
                   "report": ReportScreen, "tools": ToolsScreen}
        self.app.push_screen(screens[ev.option.id]())


# ====================================================================== 总览
class DashboardScreen(Screen):
    BINDINGS = [
        Binding("escape", "app.pop_screen", "返回"),
        Binding("1", "account(0)", "影子"),
        Binding("2", "account(1)", "模拟"),
        Binding("3", "account(2)", "实盘"),
        Binding("left_square_bracket", "bucket(-1)", "周期-"),
        Binding("right_square_bracket", "bucket(1)", "周期+"),
        Binding("r", "refresh", "刷新"),
    ]

    def __init__(self) -> None:
        super().__init__()
        self.acc_idx = 0
        self.bucket: int | None = None   # None = 自动

    def compose(self) -> ComposeResult:
        with VerticalScroll(classes="pane"):
            yield Static("", id="title-line")
            with Horizontal(classes="tiles"):
                for name in ("eq", "ret", "settle", "realized", "dd", "trades"):
                    yield Static("", id=f"t-{name}")
            with Vertical(classes="box", id="curve-box"):
                yield Static("", id="curve")
            with Vertical(classes="box", id="pos-box"):
                yield DataTable(id="pos", cursor_type="row", zebra_stripes=True)
            with Vertical(classes="box", id="opp-box"):
                yield DataTable(id="opps", cursor_type="row", zebra_stripes=True)
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#curve-box").border_title = "权益 K 线"
        self.query_one("#pos-box").border_title = "持仓"
        self.query_one("#opp-box").border_title = "最近扫到的机会"
        pos = self.query_one("#pos", DataTable)
        pos.add_columns("#", "策略", "状态", "事件", "股数", "成本", "结算兑付", "盈亏", "开仓")
        opp = self.query_one("#opps", DataTable)
        opp.add_columns("时间", "策略", "事件", "腿", "投入", "利润", "收益率", "年化")
        self.call_after_refresh(self.action_refresh)
        self.set_interval(self.app.cfg.ui.refresh_sec, self.action_refresh)  # type: ignore[attr-defined]

    def on_resize(self) -> None:
        self.call_after_refresh(self._draw_curve)

    def action_account(self, i: int) -> None:
        self.acc_idx = i
        self.action_refresh()

    def action_bucket(self, d: int) -> None:
        opts = [None] + BUCKETS[:-1]
        i = opts.index(self.bucket) if self.bucket in opts else 0
        self.bucket = opts[max(0, min(len(opts) - 1, i + d))]
        self._draw_curve()

    def action_refresh(self) -> None:
        app: PmbotApp = self.app  # type: ignore[assignment]
        mode, name = ACCOUNTS[self.acc_idx]
        self.acc = acc = app.reader.account(mode)
        c = app.palette
        tabs = Text()
        for i, (_, n) in enumerate(ACCOUNTS):
            tabs.append(f" {i + 1} {n} ", style=f"bold {BRIGHT} on #2a2c2f" if i == self.acc_idx else MUTED)
            tabs.append("  ")
        tabs.append("   ")
        tabs.append_text(engine_line())
        self.query_one("#title-line", Static).update(tabs)

        def q(i: str, t: Text) -> None:
            self.query_one(f"#t-{i}", Static).update(t)

        q("eq", tile("当前权益", money(acc.equity), BRIGHT, f"初始 {money(acc.bankroll)}"))
        q("ret", tile("收益率", f"{acc.ret:+.2%}", signed_color(acc.ret, c), "按买一价估值"))
        q("settle", tile("持有到结算", f"{acc.settle_ret:+.2%}", signed_color(acc.settle_ret, c),
                         money(acc.settle_equity)))
        q("realized", tile("已实现盈亏", f"{acc.realized:+,.2f}", signed_color(acc.realized, c), "含回滚损失"))
        q("dd", tile("最大回撤", f"{acc.max_dd:.2%}", RED if acc.max_dd > 0 else TEXT, ""))
        q("trades", tile("持仓 / 执行", f"{acc.open_count} / {acc.executions}",
                         BRIGHT, f"回滚 {acc.rollbacks} 次"))
        self._draw_curve()

        pos = self.query_one("#pos", DataTable)
        pos.clear()
        status_names = {"open": ("持有", BRIGHT), "closed": ("已卖出", TEXT), "settled": ("已结算", TEXT),
                        "rolled_back": ("已回滚", YELLOW)}
        for r in app.reader.positions(mode):
            pid, strat, status, title, shares, cost, payout, proceeds, pnl, opened = r
            sn, sc = status_names.get(status, (status, TEXT))
            pnl_t = Text("—", style=MUTED) if pnl is None else Text(f"{pnl:+.2f}", style=signed_color(pnl, c))
            pos.add_row(str(pid), strat, Text(sn, style=sc), (title or "")[:44], f"{shares:.1f}", f"{cost:.2f}",
                        "" if payout is None else f"{payout:.2f}", pnl_t, hm(opened))
        if not pos.row_count:
            pos.add_row("", "", "", Text("还没有持仓", style=MUTED), "", "", "", "", "")

        opp = self.query_one("#opps", DataTable)
        opp.clear()
        for ts, strat, title, n, capital, profit, pct, ann in app.reader.recent_opps(15):
            opp.add_row(hm(ts), strat, (title or "")[:44], str(n), f"{capital:.2f}",
                        Text(f"{profit:+.2f}", style=c.up), f"{pct:.2%}", f"{ann:.0%}" if ann else "")
        if not opp.row_count:
            opp.add_row("", "", Text("还没有扫到机会", style=MUTED), "", "", "", "", "")

    def _draw_curve(self) -> None:
        acc = getattr(self, "acc", None)
        if acc is None:
            return
        w = self.query_one("#curve", Static)
        width = chart_width(w)
        pts = acc.points or []
        slots = max(10, (width - 16) // 2)
        cs, b = candles_for(pts, slots, self.bucket)
        app: PmbotApp = self.app  # type: ignore[assignment]
        mode = ACCOUNTS[self.acc_idx][0]
        buys, sells = app.reader.trade_times(mode)
        chart = render_candles(cs, width, 12, ref=acc.bankroll, ref_label="初始资金",
                               fmt=lambda v: f"${v:,.2f}", colors=app.palette,
                               markers=bucket_marks(cs, b, buys, ("▲", YELLOW)),
                               sells=bucket_marks(cs, b, sells, ("▼", PURPLE)))
        w.update(Group(*chart))
        box = self.query_one("#curve-box")
        box.border_title = f"权益 K 线 · {BUCKET_NAMES.get(b, b)}{'（自动）' if self.bucket is None else ''}"
        box.border_subtitle = "[ ] 切换周期 · ▲ 开仓 · ▼ 平仓/结算 · ┄ 初始资金 · 权益 = 现金 + 持仓按买一价可变现价值"


# ====================================================================== 机会雷达
class RadarScreen(Screen):
    BINDINGS = [Binding("escape", "app.pop_screen", "返回"), Binding("r", "refresh", "刷新"),
                Binding("enter", "open", "看 K 线", show=True)]

    def compose(self) -> ComposeResult:
        with Vertical(classes="pane"):
            yield Static("", id="title-line")
            yield DataTable(id="radar-table", cursor_type="row", zebra_stripes=True)
        yield Footer()

    def on_mount(self) -> None:
        t = self.query_one("#radar-table", DataTable)
        t.add_columns("", "事件", "腿", "A1 买齐 ¢/套", "A3 拆卖 ¢/套", "24h 最好", "24h 机会")
        self.rows: list[dict] = []
        self.action_refresh()
        self.set_interval(30, self.action_refresh)
        t.focus()

    def action_refresh(self) -> None:
        app: PmbotApp = self.app  # type: ignore[assignment]
        db = app.reader.db
        self.rows = radar(db, 80) if db else []
        t = self.query_one("#radar-table", DataTable)
        cur = t.cursor_row
        t.clear()
        c = app.palette

        def cell(v):
            if v is None:
                return Text("—", style=MUTED)
            cents = v * 100
            style = f"bold {c.up}" if v > 0 else (YELLOW if v > -0.01 else MUTED)
            return Text(f"{cents:+.2f}", style=style, justify="right")

        for r in self.rows:
            best = max(x for x in (r["a1"], r["a3"], -9) if x is not None)
            dot = Text("●", style=c.up) if best > 0 else Text("●", style=YELLOW) if best > -0.01 else Text("·",
                                                                                                          style=MUTED)
            b = max(x for x in (r["best_a1"], r["best_a3"], -9) if x is not None)
            n_opp = Text(f"{r['opps']} 次", style=f"bold {c.up}") if r["opps"] else Text("—", style=MUTED)
            t.add_row(dot, r["title"][:56], str(r["n_legs"]), cell(r["a1"]), cell(r["a3"]), cell(b), n_opp)
        if self.rows and cur is not None:
            t.move_cursor(row=min(cur, len(self.rows) - 1))
        n_pos = sum(1 for r in self.rows if max(x or -9 for x in (r["a1"], r["a3"])) > 0)
        n_near = sum(1 for r in self.rows if -0.01 < max(x or -9 for x in (r["a1"], r["a3"])) <= 0)
        self.query_one("#title-line", Static).update(Group(
            Text.assemble(("机会雷达   ", f"bold {BRIGHT}"), ("● ", c.up), (f"一档有正空间 {n_pos}    ", TEXT),
                          ("● ", YELLOW), (f"差 1¢ 以内 {n_near}", TEXT)),
            Text("数值 = 按最优一档挂单、含手续费，每买齐 / 拆卖一套能赚（+）或差（−）几美分。"
                 "真正下单还要看深度、最小下单量和利润门槛，满足的才算「机会」。回车看 K 线", style=MUTED)))

    @on(DataTable.RowSelected, "#radar-table")
    def _sel(self, ev: DataTable.RowSelected) -> None:
        self.action_open()

    def action_open(self) -> None:
        t = self.query_one("#radar-table", DataTable)
        if self.rows and t.cursor_row is not None and t.cursor_row < len(self.rows):
            self.app.push_screen(EventScreen(self.rows[t.cursor_row]))


# ====================================================================== 事件 K 线
class EventScreen(Screen):
    BINDINGS = [
        Binding("escape", "app.pop_screen", "返回"),
        Binding("a", "edge('a1')", "A1 买齐"),
        Binding("s", "edge('a3')", "A3 拆卖"),
        Binding("d", "range('1天')", "1天"),
        Binding("w", "range('1周')", "1周"),
        Binding("m", "range('1月')", "1月"),
        Binding("l", "range('全部')", "全部"),
        Binding("r", "refresh", "刷新"),
    ]

    def __init__(self, row: dict) -> None:
        super().__init__()
        self.row = row
        self.which = "a1"
        self.range = "1周"
        self.outcomes: list = []
        self.price_pts: list = []
        self.price_name = ""

    def compose(self) -> ComposeResult:
        with VerticalScroll(classes="pane"):
            yield Static("", id="title-line")
            with Horizontal(classes="tiles"):
                for name in ("a1", "a3", "best", "opps", "legs"):
                    yield Static("", id=f"t-{name}")
            with Vertical(classes="box", id="edge-box"):
                yield Static("", id="edge")
            with Vertical(classes="box", id="price-box"):
                with Horizontal(id="price-wrap"):
                    yield OptionList(id="outcomes")
                    yield Static(Text("正在读取结果列表……", style=MUTED), id="price")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#title-line", Static).update(Text.assemble(
            (self.row["title"], f"bold {BRIGHT}"), ("   ", ""), (self.row["slug"], MUTED)))
        self.action_refresh()
        self._load_outcomes()

    def on_resize(self) -> None:
        self.call_after_refresh(self._draw_edge)
        self.call_after_refresh(self._draw_price)

    def action_refresh(self) -> None:
        app: PmbotApp = self.app  # type: ignore[assignment]
        db = app.reader.db
        self.edge_pts = {w: edge_points(db, self.row["event_id"], w) if db else [] for w in ("a1", "a3")}
        self.opp_ts = opportunity_times(db, self.row["event_id"]) if db else []
        c = app.palette

        def cents(v):
            return "—" if v is None else f"{v * 100:+.2f}¢"

        def col(v):
            return MUTED if v is None else (c.up if v > 0 else YELLOW if v > -0.01 else TEXT)

        a1 = self.edge_pts["a1"][-1][1] if self.edge_pts["a1"] else None
        a3 = self.edge_pts["a3"][-1][1] if self.edge_pts["a3"] else None
        best = max([v for _, v in self.edge_pts["a1"] + self.edge_pts["a3"]] or [None]) \
            if (self.edge_pts["a1"] or self.edge_pts["a3"]) else None
        self.query_one("#t-a1", Static).update(tile("A1 买齐 当前", cents(a1), col(a1), "每套含费"))
        self.query_one("#t-a3", Static).update(tile("A3 拆卖 当前", cents(a3), col(a3), "每套含费"))
        self.query_one("#t-best", Static).update(tile("记录内最好", cents(best), col(best), ""))
        self.query_one("#t-opps", Static).update(tile("扫到机会", f"{len(self.opp_ts)} 次", BRIGHT, ""))
        self.query_one("#t-legs", Static).update(tile("结果数", str(self.row["n_legs"]), BRIGHT, ""))
        self._draw_edge()

    def action_edge(self, which: str) -> None:
        self.which = which
        self._draw_edge()

    def action_range(self, name: str) -> None:
        self.range = name
        ol = self.query_one("#outcomes", OptionList)
        if ol.highlighted is not None and self.outcomes:
            self._load_price(self.outcomes[ol.highlighted])

    def _draw_edge(self) -> None:
        if not hasattr(self, "edge_pts"):
            return
        app: PmbotApp = self.app  # type: ignore[assignment]
        w = self.query_one("#edge", Static)
        width = chart_width(w)
        pts = [(t, v * 100) for t, v in self.edge_pts[self.which]]
        cs, b = candles_for(pts, max(10, (width - 16) // 2), chain=False, min_bucket=300)
        markers = bucket_marks(cs, b, self.opp_ts, ("▲", YELLOW))
        chart = render_candles(cs, width, 10, ref=0.0, ref_label="盈亏平衡", fmt=lambda v: f"{v:+.2f}¢",
                               colors=app.palette, markers=markers)
        w.update(Group(*chart))
        box = self.query_one("#edge-box")
        name = "A1 买齐所有 YES" if self.which == "a1" else "A3 拆分后卖出所有 YES"
        box.border_title = f"套利空间 K 线 · {name} · {BUCKET_NAMES.get(b, b)}"
        box.border_subtitle = "a / s 切换 · 虚线以上 = 有套利 · ▲ = 这个时段扫到过机会 · 每 5 分钟记录一次"

    @work(thread=True, exclusive=True, group="outcomes")
    def _load_outcomes(self) -> None:
        from ..data.gamma import build_negrisk_event
        from ..http import GAMMA, Http
        try:
            ev = build_negrisk_event(Http(timeout=20, attempts=3).get(f"{GAMMA}/events/{self.row['event_id']}"))
            outs = sorted(ev.outcomes, key=lambda o: o.name)
        except Exception as e:  # noqa: BLE001
            self.app.call_from_thread(self.query_one("#price", Static).update,
                                      Text(f"读取结果列表失败：{e}", style=RED))
            return
        self.app.call_from_thread(self._set_outcomes, outs)

    def _set_outcomes(self, outs: list) -> None:
        self.outcomes = outs
        ol = self.query_one("#outcomes", OptionList)
        ol.clear_options()
        for o in outs:
            ol.add_option(Option(o.name[:28]))
        if outs:
            ol.highlighted = 0
            self._load_price(outs[0])
        else:
            self.query_one("#price", Static).update(Text("这个事件目前没有可交易的结果", style=MUTED))

    @on(OptionList.OptionHighlighted, "#outcomes")
    def _hl(self, ev: OptionList.OptionHighlighted) -> None:
        if self.outcomes and ev.option_index < len(self.outcomes):
            self._load_price(self.outcomes[ev.option_index])

    def _load_price(self, outcome) -> None:
        self.price_name = outcome.name
        self.query_one("#price-box").border_title = f"价格 K 线 · {outcome.name} · {self.range}（读取中）"
        self._fetch_price(outcome.yes_token, outcome.name, self.range)

    @work(thread=True, exclusive=True, group="price")
    def _fetch_price(self, token: str, name: str, rng: str) -> None:
        try:
            pts = price_points(token, rng)
            err = None
        except Exception as e:  # noqa: BLE001
            pts, err = [], str(e)
        self.app.call_from_thread(self._set_price, name, rng, pts, err)

    def _set_price(self, name: str, rng: str, pts: list, err: str | None) -> None:
        if name != self.price_name or rng != self.range:
            return
        self.price_pts = pts
        self.price_err = err
        self._draw_price()

    def _draw_price(self) -> None:
        if not self.price_name:
            return
        app: PmbotApp = self.app  # type: ignore[assignment]
        w = self.query_one("#price", Static)
        if getattr(self, "price_err", None):
            w.update(Text(f"读取价格失败：{self.price_err}", style=RED))
            return
        width = chart_width(w, 70)
        cs, b = candles_for(self.price_pts, max(10, (width - 16) // 2), chain=False)
        chart = render_candles(cs, width, 12, fmt=lambda v: f"{v * 100:.1f}¢", colors=app.palette)
        w.update(Group(*chart))
        box = self.query_one("#price-box")
        box.border_title = f"价格 K 线 · {self.price_name} · {self.range} · {BUCKET_NAMES.get(b, b)}"
        box.border_subtitle = "左侧选结果 · d / w / m / l 切换 1天 / 1周 / 1月 / 全部 · 数据来自 Polymarket 官方"


# ====================================================================== 运行控制
class RunScreen(Screen):
    BINDINGS = [Binding("escape", "app.pop_screen", "返回")]

    def compose(self) -> ComposeResult:
        with Vertical(classes="pane"):
            yield Static("", id="run-status")
            yield OptionList(*self._options(), id="run-menu")
            yield RichLog(id="log", max_lines=2000, wrap=False, highlight=False, markup=False)
        yield Footer()

    SWITCH_HINT = {"scan": "记录盘口、机会、边际快照（雷达和 K 线的数据），建议一直开",
                   "paper": "模拟盘账本，只模拟成交",
                   "shadow": "影子盘账本，只模拟成交"}

    def _options(self) -> list:
        from ..config import RUN_SWITCHES, read_run_flags
        f = read_run_flags()
        opts = []
        for k, label in RUN_SWITCHES.items():
            on = getattr(f, k)
            opts.append(Option(Text.assemble(("● 开  " if on else "○ 关  ", f"bold {BRIGHT}" if on else MUTED),
                                             (label, "bold"), (f"   {self.SWITCH_HINT[k]}", MUTED)), id=f"sw:{k}"))
        opts.append(None)
        if procs.running():
            opts.append(Option(Text.assemble(("停止引擎", "bold"), ("   当前这一轮结束后退出，退出前自动备份", MUTED)),
                               id="stop"))
        else:
            opts.append(Option(Text.assemble(("启动引擎", "bold"), ("   按上面的开关在后台运行", MUTED)), id="start"))
        return opts

    def _rebuild(self) -> None:
        ol = self.query_one("#run-menu", OptionList)
        hi = ol.highlighted
        ol.clear_options()
        ol.add_options(self._options())
        if hi is not None:
            ol.highlighted = min(hi, ol.option_count - 1)

    def on_mount(self) -> None:
        self.query_one("#run-menu", OptionList).focus()
        self._engine_up = bool(procs.running())
        self._pos = 0
        self._refresh()
        self.set_interval(2, self._refresh)

    def _refresh(self) -> None:
        running = bool(procs.running())
        if running != getattr(self, "_engine_up", running):
            self._engine_up = running
            self._rebuild()
        self.query_one("#run-status", Static).update(Group(
            engine_line(),
            Text("三个开关互相独立，引擎运行中切换也会在下一轮（几秒内）生效，不用重启。", style=MUTED),
            Text("实盘不能从界面启动：需要在终端运行 pmbot run --mode live --i-understand-live 并确认", style=MUTED)))
        lines = procs.tail_log(400)
        log = self.query_one("#log", RichLog)
        if len(lines) < self._pos:
            self._pos = 0
        for ln in lines[self._pos:] if self._pos else lines[-200:]:
            style = RED if (" ERROR " in ln or "Traceback" in ln) else YELLOW if " WARNING " in ln else \
                GREEN if ("📣" in ln or "[A1]" in ln or "[A3]" in ln) else TEXT
            log.write(Text(ln, style=style))
        self._pos = len(lines)

    @on(OptionList.OptionSelected, "#run-menu")
    def _act(self, ev: OptionList.OptionSelected) -> None:
        app: PmbotApp = self.app  # type: ignore[assignment]
        oid = ev.option.id or ""
        try:
            if oid.startswith("sw:"):
                from ..config import RUN_SWITCHES, read_run_flags, set_yaml_value
                k = oid[3:]
                on = not getattr(read_run_flags(), k)
                set_yaml_value("run", k, "true" if on else "false")
                when = "下一轮生效" if procs.running() else "启动时生效"
                self.notify(f"{RUN_SWITCHES[k]}已{'打开' if on else '关闭'}（{when}）")
                self._rebuild()
            elif oid == "stop":
                if not procs.running():
                    self.notify("引擎没有在运行", severity="warning")
                    return
                app.cfg.stop_request.write_text("stop\n", encoding="utf-8")
                self.notify("已发送停止请求，几秒到一分钟内退出（会先备份）")
            elif oid == "start":
                pid = procs.start_background()
                self.notify(f"已在后台启动（PID {pid}），关掉这个界面也会继续运行")
        except Exception as e:  # noqa: BLE001
            self.notify(str(e), severity="error")
        self._refresh()


# ====================================================================== 报表
class ReportScreen(Screen):
    BINDINGS = [Binding("escape", "app.pop_screen", "返回"), Binding("r", "refresh", "刷新")]

    def compose(self) -> ComposeResult:
        with VerticalScroll(classes="pane"):
            yield Static(Text("正在生成报表……", style=MUTED), id="report-body")
        yield Footer()

    def on_mount(self) -> None:
        self.action_refresh()

    @work(thread=True, exclusive=True)
    def action_refresh(self) -> None:
        from ..reporting import combo_report, history_report, scan_report
        cfg = self.app.cfg  # type: ignore[attr-defined]
        width = max(80, self.size.width - 8)
        parts = []
        for fn in (lambda con: scan_report(cfg, con, 24), lambda con: combo_report(cfg, con, 24),
                   lambda con: history_report(cfg, con)):
            try:
                parts.append(render_rich(fn, width))
            except Exception as e:  # noqa: BLE001
                parts.append(Text(f"报表出错：{e}", style=RED))
        self.app.call_from_thread(self.query_one("#report-body", Static).update, Group(*parts))


# ====================================================================== 工具
class ToolsScreen(Screen):
    BINDINGS = [Binding("escape", "app.pop_screen", "返回")]

    def compose(self) -> ComposeResult:
        with Vertical(classes="pane"):
            yield OptionList(
                Option(Text.assemble(("连接检查", "bold"), ("   Gamma / CLOB 是否可访问、密钥是否配置", MUTED)), id="check"),
                Option(Text.assemble(("立即备份", "bold"), ("   把数据推到 GitHub 私有仓库", MUTED)), id="backup"),
                Option(Text.assemble(("紧急停止：打开 / 关闭", "bold"), ("   打开后不再开新仓（已有持仓照常管理）", MUTED)),
                       id="kill"),
                id="run-menu",
            )
            yield RichLog(id="log", wrap=True, markup=False)
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#run-menu", OptionList).focus()

    @on(OptionList.OptionSelected, "#run-menu")
    def _act(self, ev: OptionList.OptionSelected) -> None:
        app: PmbotApp = self.app  # type: ignore[assignment]
        log = self.query_one("#log", RichLog)
        if ev.option.id == "kill":
            ks = app.cfg.kill_switch
            if ks.exists():
                ks.unlink()
                log.write(Text("紧急停止已关闭，恢复开新仓", style=GREEN))
            else:
                ks.write_text("stop\n", encoding="utf-8")
                log.write(Text("紧急停止已打开：不再开新仓", style=RED))
        else:
            log.write(Text(f"{'连接检查' if ev.option.id == 'check' else '备份'}中……", style=MUTED))
            self._run_tool(ev.option.id)

    @work(thread=True)
    def _run_tool(self, which: str) -> None:
        cfg = self.app.cfg  # type: ignore[attr-defined]
        try:
            if which == "check":
                from argparse import Namespace

                from ..cli import cmd_check
                out = render_rich(lambda con: _with_console(con, cmd_check, Namespace(config=None, wallet=False)),
                                  100)
            else:
                from ..backup import Backup
                out = Text(Backup(cfg).run("手动"), style=GREEN)
        except Exception as e:  # noqa: BLE001
            out = Text(f"出错：{e}", style=RED)
        self.app.call_from_thread(self.query_one("#log", RichLog).write, out)


def _with_console(con: Console, fn, args) -> None:
    from .. import cli
    old = cli.con
    cli.con = con
    try:
        fn(args)
    finally:
        cli.con = old


# ====================================================================== 应用
class PmbotApp(App):
    CSS_PATH = "app.tcss"
    TITLE = "pmbot"
    ENABLE_COMMAND_PALETTE = False

    def __init__(self, cfg: Settings | None = None) -> None:
        super().__init__()
        self.cfg = cfg or load_settings()
        self.reader = Reader(self.cfg)
        self.palette = Colors.from_setting(self.cfg.ui.cn_colors)

    def on_mount(self) -> None:
        self.push_screen(HomeScreen())

    def on_unmount(self) -> None:
        self.reader.close()


def run_tui() -> int:
    PmbotApp().run()
    return 0
