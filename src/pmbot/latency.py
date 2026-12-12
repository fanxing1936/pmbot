"""测量本机到 Polymarket 接口的延迟。在每台候选 VPS 上跑一下，选延迟最低的。

用法：python scripts/latency_check.py   （只依赖 httpx）
"""
from __future__ import annotations

import statistics
import time

import httpx

TARGETS = {
    "CLOB 盘口": ("GET", "https://clob.polymarket.com/time"),
    "Gamma 事件": ("GET", "https://gamma-api.polymarket.com/events?limit=1"),
}


def main(n: int = 20) -> None:
    with httpx.Client(timeout=15) as c:
        for name, (m, url) in TARGETS.items():
            c.request(m, url)  # 预热，建立 TLS 连接
            ts, fails = [], 0
            for _ in range(n):
                t = time.perf_counter()
                try:
                    c.request(m, url).raise_for_status()
                    ts.append((time.perf_counter() - t) * 1000)
                except httpx.HTTPError:
                    fails += 1
            if ts:
                ts.sort()
                print(f"{name:10s} 中位 {statistics.median(ts):6.1f}ms  p90 {ts[int(len(ts) * .9) - 1]:6.1f}ms  "
                      f"失败 {fails}/{n}")
            else:
                print(f"{name:10s} 全部失败")


if __name__ == "__main__":
    main()
