"""GitHub 数据集导入：Jon-Becker/prediction-market-analysis（MIT 协议）。

数据包：https://s3.jbecker.dev/data.tar.zst（压缩后约 36 GiB，仓库 README 给出的官方下载地址）
本模块用"流式下载 + 边解压边挑选"的方式，只保留 Polymarket 的 markets 和一部分 trades，
不需要先把 36 GiB 存到硬盘上，但网络流量仍然要读完到所需文件为止。

也可以手动下载解压后，用 import_local() 从本地目录导入。

数据只有成交记录，没有盘口深度，所以只用于：价格校准、negRisk 结果统计。不能回放 A1/A3 的深度套利。
"""
from __future__ import annotations

import logging
import random
import tarfile
from pathlib import Path

from ..http import GAMMA, Http
from .store import HistoryStore

log = logging.getLogger(__name__)
DATASET_URL = "https://s3.jbecker.dev/data.tar.zst"
DATASET_SIZE_GIB = 36


def stream_extract(dest: Path, max_trade_files: int = 20, progress=None) -> dict:
    """流式下载并只解压 Polymarket markets（全部）和前 max_trade_files 个 trades 文件。"""
    import httpx
    import zstandard

    dest.mkdir(parents=True, exist_ok=True)
    got_markets = got_trades = 0
    read = {"bytes": 0}

    class Counting:
        def __init__(self, it):
            self.it = it
            self.buf = b""

        def read(self, n=-1):
            while n < 0 or len(self.buf) < n:
                try:
                    chunk = next(self.it)
                except StopIteration:
                    break
                read["bytes"] += len(chunk)
                if progress:
                    progress(read["bytes"])
                self.buf += chunk
            if n < 0:
                out, self.buf = self.buf, b""
            else:
                out, self.buf = self.buf[:n], self.buf[n:]
            return out

    with httpx.stream("GET", DATASET_URL, timeout=60, follow_redirects=True) as r:
        r.raise_for_status()
        raw = Counting(r.iter_bytes(1 << 20))
        with zstandard.ZstdDecompressor().stream_reader(raw) as zr, tarfile.open(fileobj=zr, mode="r|") as tar:
            seen_trades_dir = False
            for m in tar:
                name = m.name
                if not m.isfile() or not name.endswith(".parquet"):
                    if seen_trades_dir and "polymarket/trades" not in name and got_trades >= max_trade_files:
                        break
                    continue
                if "/polymarket/markets/" in name:
                    tar.extract(m, dest, filter="data")
                    got_markets += 1
                elif "/polymarket/trades/" in name:
                    seen_trades_dir = True
                    if got_trades < max_trade_files:
                        tar.extract(m, dest, filter="data")
                        got_trades += 1
                if got_markets and got_trades >= max_trade_files:
                    break
    return {"market_files": got_markets, "trade_files": got_trades, "downloaded_gib": read["bytes"] / 2**30}


def _token_outcomes(http: Http, tokens: list[str]) -> dict[str, tuple[str, float]]:
    """token → (conditionId, 该 token 的最终兑付价)。通过 Gamma 查询（已关闭的市场需要 closed=true）。"""
    import json

    out: dict[str, tuple[str, float]] = {}
    for i in range(0, len(tokens), 50):
        ch = tokens[i:i + 50]
        for extra in ([("closed", "true")], []):
            rows = http.get(f"{GAMMA}/markets", params=[("clob_token_ids", t) for t in ch] + [("limit", 500)] + extra)
            for m in rows or []:
                if not m.get("closed"):
                    continue
                toks = json.loads(m.get("clobTokenIds") or "[]")
                prices = json.loads(m.get("outcomePrices") or "[]")
                for t, p in zip(toks, prices):
                    if float(p) in (0.0, 1.0):
                        out[t] = (m.get("conditionId"), float(p))
    return out


def import_local(store: HistoryStore, root: Path, max_tokens: int = 3000, per_token: int = 20,
                 progress=None) -> dict:
    """从本地解压目录导入 trades 样本。root 下应有 .../polymarket/trades/*.parquet。"""
    import pyarrow.parquet as pq

    files = sorted(root.rglob("polymarket/trades/*.parquet"))
    if not files:
        raise FileNotFoundError(f"{root} 下没有找到 polymarket/trades/*.parquet")
    samples: dict[str, list[tuple[int, float]]] = {}
    for fi, f in enumerate(files):
        if progress:
            progress(fi + 1, len(files))
        t = pq.read_table(f, columns=["block_number", "maker_asset_id", "taker_asset_id",
                                      "maker_amount", "taker_amount"]).to_pylist()
        for row in t:
            ma, ta = str(row["maker_asset_id"]), str(row["taker_asset_id"])
            mamt, tamt = float(row["maker_amount"] or 0), float(row["taker_amount"] or 0)
            if not mamt or not tamt:
                continue
            if ma == "0":            # maker 付 USDC 买 token
                token, price = ta, mamt / tamt
            elif ta == "0":          # taker 付 USDC 买 maker 的 token
                token, price = ma, tamt / mamt
            else:
                continue
            if not 0.01 <= price <= 0.99:
                continue
            lst = samples.setdefault(token, [])
            if len(lst) < per_token * 5:
                lst.append((int(row["block_number"]), price))
        if len(samples) >= max_tokens * 2:
            break
    tokens = list(samples)[:max_tokens]
    outcomes = _token_outcomes(Http(), tokens)
    rows = []
    for tok in tokens:
        if tok not in outcomes:
            continue
        cid, payout = outcomes[tok]
        pts = samples[tok]
        for blk, px in random.sample(pts, min(per_token, len(pts))):
            rows.append(("github", cid, tok, float(blk), px, payout))  # ts 字段存区块号
    store.add_obs(rows)
    store.set_meta("github_import_files", str(len(files)))
    return {"trade_files": len(files), "tokens_sampled": len(tokens), "tokens_resolved": len(outcomes),
            "observations": len(rows)}
