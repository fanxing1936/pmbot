"""从官方接口抓取已结算市场的历史价格（预积累数据，source='api'）。

做法：取最近结算的事件 → 每个市场在结算前 1 天 / 7 天的 YES 价格 → 配上真实结果。
同时统计非增强型 negRisk 事件"全部判 NO"的比例。
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from ..data.gamma import _jl, _parse_dt, market_resolution
from ..http import GAMMA, Http
from .store import HistoryStore

log = logging.getLogger(__name__)
HORIZONS_H = (24, 24 * 7)


def _price_at(client, token: str, when: datetime) -> float | None:
    try:
        pts = []
        for page in client.list_price_history(asset_id=token, start=when - timedelta(hours=6), end=when):
            pts.extend(page.items)
        return float(pts[-1].price) if pts else None
    except Exception as e:  # noqa: BLE001 单个市场失败跳过
        log.debug("价格历史失败 %s：%s", token[:10], e)
        return None


def fetch_api_history(store: HistoryStore, max_events: int = 300, progress=None) -> dict:
    from polymarket import PublicClient

    http = Http()
    n_obs = n_ev = n_nr = 0
    cursor = None
    with PublicClient() as client:
        while n_ev < max_events:
            params = {"closed": "true", "limit": 50, "order": "endDate", "ascending": "false"}
            if cursor:
                params["after_cursor"] = cursor
            d = http.get(f"{GAMMA}/events/keyset", params=params)
            evs = d.get("events") or []
            if not evs:
                break
            cursor = d.get("next_cursor")
            for e in evs:
                if n_ev >= max_events:
                    break
                n_ev += 1
                if progress:
                    progress(n_ev, max_events)
                markets = e.get("markets") or []
                res = [market_resolution(m) for m in markets]
                if e.get("negRisk") and not e.get("negRiskAugmented") and res and all(r is not None for r in res):
                    store.add_negrisk_outcome("api", str(e.get("id")), len(res), all(r == 0 for r in res))
                    n_nr += 1
                rows = []
                for m, r in zip(markets, res):
                    if r not in (0.0, 1.0):
                        continue
                    end = _parse_dt(m.get("closedTime", "").replace(" ", "T").replace("+00", "+00:00")) \
                        or _parse_dt(m.get("endDate"))
                    toks = _jl(m.get("clobTokenIds")) or []
                    if not end or not toks:
                        continue
                    for h in HORIZONS_H:
                        t = end - timedelta(hours=h)
                        px = _price_at(client, toks[0], t)
                        if px is not None:
                            rows.append(("api", m.get("conditionId"), toks[0], t.timestamp(), px, r))
                store.add_obs(rows)
                n_obs += len(rows)
            if not cursor:
                break
    store.set_meta("api_history_last_run", datetime.now(timezone.utc).isoformat())
    return {"events": n_ev, "observations": n_obs, "negrisk_events": n_nr}
