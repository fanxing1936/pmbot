"""交易接口：PaperTrader（模拟，按真实盘口撮合）和 LiveTrader（官方 SDK 实盘）。

执行逻辑（executor.py）只依赖 Trader 这个接口，所以模拟盘和实盘走的是同一套代码。
"""
from __future__ import annotations

import dataclasses
import logging
import os
from dataclasses import dataclass
from typing import Protocol

from ..data.books import Book, fetch_books
from ..http import Http
from ..pricing.fees import FeeSchedule

log = logging.getLogger(__name__)

# NegRiskAdapter.convertPositions(bytes32 marketId, uint256 indexSet, uint256 amount)
# 源码：github.com/Polymarket/neg-risk-ctf-adapter/src/NegRiskAdapter.sol
# 转换 k 个 NO → 返还 (k−1)×amount 抵押品 + 其余每个题目各 amount 个 YES（扣除市场 feeBips）
CONVERT_SIGNATURE = "convertPositions(bytes32,uint256,uint256)"


@dataclass
class OrderReq:
    token: str
    side: str            # BUY / SELL
    price: float         # 限价（买：最高价；卖：最低价）
    shares: float
    fees: FeeSchedule
    kind: str = "FOK"    # FOK：全部成交否则撤销；FAK：能成交多少算多少


@dataclass
class Fill:
    ok: bool
    shares: float = 0.0
    notional: float = 0.0   # 成交金额（不含费）
    fee: float = 0.0
    error: str = ""

    @property
    def avg_price(self) -> float:
        return self.notional / self.shares if self.shares else 0.0


class Trader(Protocol):
    is_live: bool

    def books(self, tokens: list[str], strict: bool = False) -> dict[str, Book]: ...
    def post_batch(self, orders: list[OrderReq]) -> list[Fill]: ...
    def split(self, condition_id: str, amount: float) -> None: ...
    def convert(self, neg_risk_market_id: str, index_set: int, amount: float) -> None: ...
    def redeem(self, condition_id: str) -> None: ...


def simulate_fill(book: Book | None, o: OrderReq) -> Fill:
    """按盘口逐档撮合一笔订单（不改动盘口）。"""
    if book is None:
        return Fill(False, error="没有盘口")
    levels = book.asks if o.side == "BUY" else book.bids
    left, got, notional, fee = o.shares, 0.0, 0.0, 0.0
    for price, size in levels:
        if (o.side == "BUY" and price > o.price + 1e-12) or (o.side == "SELL" and price < o.price - 1e-12):
            break
        q = min(left, size)
        got += q
        notional += q * price
        fee += o.fees.fee(q, price)
        left -= q
        if left <= 1e-9:
            break
    if o.kind == "FOK" and left > 1e-9:
        return Fill(False, error="fok_not_filled")
    if got <= 0:
        return Fill(False, error="fak_not_filled")
    return Fill(True, got, notional, fee)


class PaperTrader:
    """模拟盘：下单时重新拉取最新盘口，按真实挂单撮合。链上操作（split/convert/redeem）只记日志。"""
    is_live = False

    def __init__(self, http: Http | None = None, account: str | None = None):
        from .liquidity import ConsumedLiquidity
        self.http = http or Http()
        path = None
        if account:
            from ..config import ROOT
            path = ROOT / "data" / f"consumed_{account}.json"
        self.consumed = ConsumedLiquidity(path=path)   # 模拟成交吃掉的挂单，之后一段时间内从盘口里扣掉

    def books(self, tokens: list[str], strict: bool = False) -> dict[str, Book]:
        return self.consumed.apply_all(fetch_books(self.http, tokens, workers=2, strict=strict))

    def post_batch(self, orders: list[OrderReq]) -> list[Fill]:
        bk = self.books(list({o.token for o in orders}))
        fills = [simulate_fill(bk.get(o.token), o) for o in orders]
        for o, f in zip(orders, fills):
            if f.ok and bk.get(o.token) is not None:
                self.consumed.record_fill(bk[o.token], o.side, o.price, f.shares)
        return fills

    def split(self, condition_id: str, amount: float) -> None:
        log.info("[模拟] split %.2f pUSD @ %s", amount, condition_id[:10])

    def convert(self, neg_risk_market_id: str, index_set: int, amount: float) -> None:
        log.info("[模拟] convert indexSet=%s amount=%.2f", bin(index_set), amount)

    def redeem(self, condition_id: str) -> None:
        log.info("[模拟] redeem %s", condition_id[:10])


class LiveTrader:
    """实盘：官方 polymarket-client SDK。

    - 每条腿用"限价 + FOK"：限价 = 规划好的最差价，股数精确，价格有上限，不成交就撤销
    - 批量接口每次最多 15 单（官方限制）
    - 私钥只从环境变量 / .env 读取，不打印、不落盘
    """
    is_live = True
    BATCH = 15

    def __init__(self):
        from ..config import load_env as load_dotenv
        from polymarket import SecureClient
        from polymarket.auth import BuilderApiKey

        load_dotenv()
        pk = os.environ.get("PM_PRIVATE_KEY")
        if not pk:
            raise RuntimeError("实盘需要在 .env 里设置 PM_PRIVATE_KEY（见 config/.env.example）")
        kw = {"private_key": pk}
        if os.environ.get("PM_WALLET"):
            kw["wallet"] = os.environ["PM_WALLET"]
        if os.environ.get("PM_BUILDER_API_KEY"):
            kw["api_key"] = BuilderApiKey(
                key=os.environ["PM_BUILDER_API_KEY"],
                secret=os.environ.get("PM_BUILDER_SECRET", ""),
                passphrase=os.environ.get("PM_BUILDER_PASSPHRASE", ""),
            )
        self.client = SecureClient.create(**kw)
        self.http = Http()

    def books(self, tokens: list[str], strict: bool = False) -> dict[str, Book]:
        return fetch_books(self.http, tokens, workers=2, strict=strict)

    def post_batch(self, orders: list[OrderReq]) -> list[Fill]:
        out: list[Fill] = []
        for i in range(0, len(orders), self.BATCH):
            chunk = orders[i:i + self.BATCH]
            signed = []
            for o in chunk:
                so = self.client.create_limit_order(token_id=o.token, price=str(o.price),
                                                    size=f"{o.shares:.2f}", side=o.side)
                # order_type 不在签名内容里，可以把限价单改成 FOK/FAK 提交
                signed.append(dataclasses.replace(so, order_type=o.kind))
            res = self.client.post_orders(signed)
            for o, r in zip(chunk, res):
                out.append(self._to_fill(o, r))
        return out

    @staticmethod
    def _to_fill(o: OrderReq, r) -> Fill:
        if not getattr(r, "ok", False):
            return Fill(False, error=f"{getattr(r, 'code', '')}: {getattr(r, 'message', '')}")
        if r.status != "matched":
            return Fill(False, error=f"状态 {r.status}（未立即成交）")
        making, taking = float(r.making_amount), float(r.taking_amount)
        shares, notional = (taking, making) if o.side == "BUY" else (making, taking)
        px = notional / shares if shares else 0.0
        return Fill(True, shares, notional, o.fees.fee(shares, px))

    def split(self, condition_id: str, amount: float) -> None:
        self.client.split_position(condition_id=condition_id, amount=int(round(amount * 1e6))).wait()

    def convert(self, neg_risk_market_id: str, index_set: int, amount: float) -> None:
        from eth_abi.abi import encode
        from eth_utils.crypto import keccak
        from polymarket._internal.actions.relayer.calls import TransactionCall

        adapter = self.client._ctx.environment_config.neg_risk_adapter
        data = keccak(text=CONVERT_SIGNATURE)[:4] + encode(
            ["bytes32", "uint256", "uint256"],
            [bytes.fromhex(neg_risk_market_id.removeprefix("0x")), index_set, int(round(amount * 1e6))])
        self.client.execute_transaction(calls=[TransactionCall(to=adapter, data="0x" + data.hex())]).wait()

    def redeem(self, condition_id: str) -> None:
        self.client.redeem_positions(condition_id=condition_id).wait()

    def cancel_all(self) -> None:
        self.client.cancel_all()
