import time

from rich.cells import cell_len

from pmbot.charts import Candle, render_candles
from pmbot.data.books import Book
from pmbot.execution.liquidity import ConsumedLiquidity
from pmbot.kline import auto_bucket, candles_for, chain_opens, to_ohlc


def test_to_ohlc_buckets():
    pts = [(0, 1.0), (10, 3.0), (20, 0.5), (59, 2.0), (60, 2.5), (130, 1.0)]
    cs = to_ohlc(pts, 60)
    assert [(c.ts, c.open, c.high, c.low, c.close, c.n) for c in cs] == [
        (0, 1.0, 3.0, 0.5, 2.0, 4), (60, 2.5, 2.5, 2.5, 2.5, 1), (120, 1.0, 1.0, 1.0, 1.0, 1)]


def test_chain_opens_connects_candles():
    cs = chain_opens([Candle(0, 1, 1, 1, 1), Candle(60, 2, 2, 2, 2)])
    assert cs[1].open == 1 and cs[1].low == 1 and cs[1].close == 2


def test_auto_bucket_fits():
    assert auto_bucket(3600, 60) == 60
    assert auto_bucket(86400 * 7, 30) == 21600
    cs, b = candles_for([(i * 30.0, 1500 + i) for i in range(500)], 40)
    assert len(cs) <= 40


def test_render_candles_fits_width_and_marks():
    now = time.time()
    cs = [Candle(now + i * 60, 100 + i, 102 + i, 99 + i, 101 + i if i % 2 else 99 + i) for i in range(80)]
    for width in (40, 100, 160):
        rows = render_candles(cs, width, 10, ref=120, ref_label="初始资金", markers={79: ("▲", "yellow")},
                              sells={78: ("▼", "magenta")})
        assert all(cell_len(r.plain) <= width + 2 for r in rows), width
        joined = "\n".join(r.plain for r in rows)
        assert "初始资金" in joined and any(ch in joined for ch in "▐▌▗▖▝▘")
    assert "▲" in joined and "▼" in joined


def test_render_empty():
    assert "暂无数据" in render_candles([], 80)[0].plain


def test_consumed_liquidity_prevents_double_fill():
    book = Book("t", asks=[(0.10, 50), (0.11, 100)], bids=[(0.09, 30)], ts_ms=0, min_size=5, tick=0.01)
    c = ConsumedLiquidity(ttl=60)  # 短上限，测试过期
    c.record_fill(book, "BUY", 0.11, 80)      # 吃掉 0.10×50 + 0.11×30
    b2 = c.apply(book)
    assert b2.asks == [(0.11, 70)] and b2.bids == [(0.09, 30)]
    assert c.apply(book, now=time.time() + 120).asks == book.asks   # 过期后恢复


def test_consumed_persists_while_level_stays_and_resets_when_gone():
    book = Book("t", asks=[(0.10, 50)], bids=[], ts_ms=0, min_size=5, tick=0.01)
    c = ConsumedLiquidity()
    c.record_fill(book, "BUY", 0.10, 50)
    later = time.time() + 3 * 3600
    assert c.apply(book, now=later).asks == []               # 同一批挂单还在 → 几小时后仍算已吃掉
    gone = Book("t", asks=[(0.12, 10)], bids=[], ts_ms=0, min_size=5, tick=0.01)
    c.apply(gone, now=later)                                  # 0.10 这一档从盘口消失过
    assert c.apply(book, now=later).asks == [(0.10, 50)]     # 之后再出现 → 新的流动性


def test_consumed_survives_restart(tmp_path):
    book = Book("t", asks=[(0.10, 50)], bids=[], ts_ms=0, min_size=5, tick=0.01)
    c = ConsumedLiquidity(path=tmp_path / "c.json")
    c.record_fill(book, "BUY", 0.10, 20)
    c2 = ConsumedLiquidity(path=tmp_path / "c.json")      # 模拟引擎重启
    assert c2.apply(book).asks == [(0.10, 30)]
