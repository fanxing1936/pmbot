"""终端 K 线图（蜡烛图）渲染。

每根蜡烛占 1 列，蜡烛之间空 1 列；纵向用半格字符（▀ ▄），分辨率是行数的 2 倍。
返回 rich.Text 列表，Textual 和普通 rich 输出都能直接用。
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Callable, Sequence

from rich.cells import cell_len
from rich.text import Text

# ai-hedge-fund 风格的配色：绿 = 涨/盈利，红 = 跌/亏损，青 = 数据/参考线，其余保持安静
GREEN = "#2bd97c"
RED = "#f87171"
CYAN = "#22d3ee"
YELLOW = "#fbbf24"
TEXT = "#d9e6e0"
BRIGHT = "#f2f7f4"
MUTED = "#5f7268"
FAINT = "#2b3a32"
BG = "#0b100e"
REF = "#1f7a8a"     # 参考线标签
BASE = "#26302b"    # 基准线：淡灰实线
CANDLE_UP = "#4fd18b"     # 蜡烛配色：柔和的绿 / 红
CANDLE_DOWN = "#f0716b"
MA_DOT = "#38bdf8"


@dataclass(frozen=True)
class Candle:
    ts: float      # 这根 K 线的开始时间
    open: float
    high: float
    low: float
    close: float
    n: int = 1     # 这根 K 线里有多少个原始数据点

    @property
    def up(self) -> bool:
        return self.close >= self.open


@dataclass(frozen=True)
class Colors:
    up: str = CANDLE_UP
    down: str = CANDLE_DOWN

    @classmethod
    def from_setting(cls, cn_style: bool) -> "Colors":
        """cn_style=True：红涨绿跌（A 股习惯）。"""
        return cls(up=CANDLE_DOWN, down=CANDLE_UP) if cn_style else cls()


def _time_fmt(span: float, bucket: float) -> Callable[[float], str]:
    if span < 86400 * 0.9:
        f = "%H:%M"
    elif bucket >= 86400:
        f = "%m-%d"
    else:
        f = "%m-%d %H:%M"
    return lambda t: time.strftime(f, time.localtime(t))


PURPLE = "#a78bfa"


def moving_average(candles: Sequence[Candle], n: int) -> list[float | None]:
    out: list[float | None] = []
    acc = 0.0
    for i, c in enumerate(candles):
        acc += c.close
        if i >= n:
            acc -= candles[i - n].close
        out.append(acc / n if i >= n - 1 else None)
    return out


def render_candles(
    candles: Sequence[Candle],
    width: int,
    height: int = 14,
    *,
    ref: float | None = None,
    ref_label: str = "",
    fmt: Callable[[float], str] = lambda v: f"{v:,.2f}",
    colors: Colors = Colors(),
    markers: dict[int, tuple[str, str]] | None = None,
    sells: dict[int, tuple[str, str]] | None = None,
    ma: int | None = 10,
    pad_ratio: float = 0.08,
) -> list[Text]:
    """画 K 线图（风格：实体两格宽、影线细且居中、均线是青色点线、买卖标记紧贴蜡烛）。

    ref：参考线（如初始资金、盈亏平衡 0），暗青色虚线，右侧标注。
    markers：{蜡烛序号: (字符, 颜色)}，画在蜡烛下方（如 ▲ 开仓 / 出现机会）。
    sells：{蜡烛序号: (字符, 颜色)}，画在蜡烛上方（如 ▼ 平仓）。
    ma：均线周期（按收盘价），None 不画。
    """
    if not candles:
        return [Text("  暂无数据", style=MUTED)]
    height = max(4, height)
    markers, sells = markers or {}, sells or {}

    # ---- 先粗算右侧坐标轴宽度，决定能放多少根蜡烛
    est_gutter = max(cell_len(fmt(c.close)) for c in (candles[0], candles[-1])) + 4 +         (cell_len(ref_label) + 1 if ref_label else 0)
    plot_w = max(10, width - est_gutter)
    # 每根蜡烛占两格，用左右半格方块拼成：实体正好一格宽、居中在两格的交界上，
    # 两侧各留半格空隙；影线用两侧的 1/8 竖条拼成居中的细线
    body_w = 2
    step = 2
    slots = max(1, plot_w // step)
    shown = list(candles[-slots:])
    offset = len(candles) - len(shown)
    avg = moving_average(candles, ma)[offset:] if ma and len(candles) >= ma else [None] * len(shown)

    # ---- 价格范围
    lo = min(c.low for c in shown)
    hi = max(c.high for c in shown)
    if ref is not None:
        lo, hi = min(lo, ref), max(hi, ref)
    span = hi - lo
    if span <= 1e-12:
        span = abs(hi) * 0.01 or 1.0
        lo, hi = lo - span / 2, hi + span / 2
    pad = span * pad_ratio
    lo, hi = lo - pad * 1.5, hi + pad * 1.5      # 多留一点，放 ▲▼ 标记
    levels = height * 2

    def sub(v: float) -> int:
        return max(0, min(levels - 1, round((v - lo) / (hi - lo) * (levels - 1))))

    # ---- 画布
    grid = [[(" ", "") for _ in range(plot_w)] for _ in range(height)]   # grid[行(0=顶)][列]

    def put(row: int, col: int, ch: str, st: str) -> None:
        if 0 <= row < height and 0 <= col < plot_w:
            grid[row][col] = (ch, st)

    ref_row = None
    if ref is not None:
        ref_row = height - 1 - sub(ref) // 2
        for x in range(plot_w):
            put(ref_row, x, "─", BASE)

    left_pad = plot_w - ((len(shown) - 1) * step + body_w)
    xs = [left_pad + i * step for i in range(len(shown))]

    # 均线：画在蜡烛之间的空隙和空白处，点线
    for i, v in enumerate(avg):
        if v is None:
            continue
        # 每格一个点：左格取和上一根的中间值，让点线更连贯
        prev = avg[i - 1] if i > 0 and avg[i - 1] is not None else v
        for x, val in ((xs[i], (prev + v) / 2), (xs[i] + 1, v)):
            rr = height - 1 - sub(val) // 2
            if x < plot_w and grid[rr][x][0] in (" ", "─"):
                put(rr, x, "•", MA_DOT)

    for i, c in enumerate(shown):
        color = colors.up if c.up else colors.down
        b0, b1 = sorted((sub(c.open), sub(c.close)))
        w0, w1 = sub(c.low), sub(c.high)
        for row in range(height):
            upper, lower = (height - 1 - row) * 2 + 1, (height - 1 - row) * 2
            ub, lb = b0 <= upper <= b1, b0 <= lower <= b1
            uw, lw = w0 <= upper <= w1, w0 <= lower <= w1
            if ub and lb:
                chs = "▐▌"
            elif ub:
                chs = "▝▘"
            elif lb:
                chs = "▗▖"
            elif uw or lw:
                chs = "▕▏"
            else:
                continue
            for k, ch in enumerate(chs):
                put(row, xs[i] + k, ch, color)
        top_row = height - 1 - w1 // 2
        bot_row = height - 1 - w0 // 2
        if i + offset in sells:
            ch, st = sells[i + offset]
            put(top_row - 1, xs[i] + (body_w - 1) // 2, ch, st)
        if i + offset in markers:
            ch, st = markers[i + offset]
            put(bot_row + 1, xs[i] + (body_w - 1) // 2, ch, st)

    # ---- 右侧坐标轴
    last = shown[-1]
    labels: dict[int, tuple[str, str]] = {}
    for row in (0, height // 2, height - 1):
        v = lo + ((height - 1 - row) * 2 + 0.5) / (levels - 1) * (hi - lo)
        labels[row] = (fmt(v), MUTED)
    if ref_row is not None:
        labels[ref_row] = (f"{fmt(ref)} {ref_label}".rstrip(), CYAN)
    last_row = height - 1 - sub(last.close) // 2
    last_color = colors.up if last.up else colors.down
    labels[last_row] = (f" {fmt(last.close)} ", f"bold {BG} on {last_color}")

    rows: list[Text] = []
    for r in range(height):
        line = Text()
        for ch, st in grid[r]:
            line.append(ch, style=st)
        if r in labels:
            s_, st = labels[r]
            line.append(" ◂" if r == last_row else " ─", style=last_color if r == last_row else FAINT)
            line.append(s_, style=st)
        rows.append(line)

    # ---- 时间轴
    tf = _time_fmt(shown[-1].ts - shown[0].ts, shown[1].ts - shown[0].ts if len(shown) > 1 else 0)
    axis = [" "] * plot_w
    x_next = 0
    for i, c in enumerate(shown):
        lab = tf(c.ts)
        pos = xs[i]
        if pos >= x_next and pos + len(lab) <= plot_w:
            axis[pos:pos + len(lab)] = list(lab)
            x_next = pos + len(lab) + 3
    rows.append(Text("".join(axis), style=MUTED))
    if ma and any(v is not None for v in avg):
        rows.append(Text.assemble(("• • ", MA_DOT), (f"{ma} 根均线", MUTED)))
    for r in rows:   # 宽度不够时裁掉，不要折行
        r.no_wrap = True
        r.overflow = "crop"
    return rows


def render_bars(values: Sequence[float], width: int, color: str = CYAN, height: int = 3) -> list[Text]:
    """简单的柱状图（例如每个时段的机会次数），和 K 线按同样的列对齐方式排列。"""
    if not values:
        return []
    slots = max(1, (width + 1) // 2)
    vals = list(values[-slots:])
    top = max(vals) or 1
    blocks = " ▁▂▃▄▅▆▇█"
    left_pad = width - (len(vals) * 2 - 1)
    out = []
    for row in range(height - 1, -1, -1):
        t = Text(" " * max(0, left_pad))
        for i, v in enumerate(vals):
            lvl = v / top * height * 8 - row * 8
            t.append(blocks[max(0, min(8, round(lvl)))], style=color)
            if i < len(vals) - 1:
                t.append(" ")
        out.append(t)
    return out
