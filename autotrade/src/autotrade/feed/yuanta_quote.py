"""元大國內行情（A-008、D-236）的純邏輯：拆 `OnGetMktAll` 的欄位、從一連串的報價做出逐筆成交。不連元大。

元大的行情元件沒有可靠的逐筆事件（`OnGetTickData` 訂了也不來，2026-12-03 實測），但每一次報價都帶「總量」：
總量變大＝有新的成交，增加的口數就是這段時間成交的口數，成交價取這一次報價的成交價。
兩次報價之間如果成交了好幾筆，會合成一筆（口數加總、價格是最後一筆）——微台一秒內的報價很密（20 秒 600 多次），影響很小。

寫出來的檔跟行情中繼（tickrelay）同一個格式（`t,price,size,bid,ask`），交易程式不用改。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, time, timedelta

from autotrade.feed.recorded import HEADER
from autotrade.model import TAIPEI, require_taipei

# OnGetMktAll 的欄位（元件 2.1.2.9 實測，順序同說明文件；最後還有一個 ReqType，不在這裡）
MKT_ALL_FIELDS = (
    "symbol",
    "ref",
    "open",
    "high",
    "low",
    "up",
    "down",
    "match_time",
    "match_price",
    "match_qty",
    "total_qty",
    "bid_qtys",
    "bid_prices",
    "ask_qtys",
    "ask_prices",
    "fdb_price",
    "fdb_qty",
    "fds_price",
    "fds_qty",
)
MATCH_TIME_DIGITS = 12  # HHMMSS＋六位小數秒，例 235731262000＝23:57:31.262000
FUTURE_SLACK = timedelta(
    hours=1
)  # 成交時間比收到的時間晚這麼多，就是前一天的（半夜剛過收到 23:59 的成交）


class QuoteFormatError(ValueError):
    """元大回來的行情跟實測過的格式不一樣。"""


@dataclass(frozen=True)
class Quote:
    """一次報價裡要用的部分。價格單位是點，量是口；沒有買價或賣價是 None。"""

    symbol: str
    ts: datetime
    price: float
    qty: int
    total: int
    bid: float | None
    ask: float | None


def match_time(text: str, received: datetime) -> datetime:
    """成交時間（HHMMSSffffff）接上日期：用收到的日期，成交時間比收到時間晚超過一小時就是前一天的。"""
    received = require_taipei(received, "收到報價的時間")
    if len(text) != MATCH_TIME_DIGITS or not text.isdigit():
        raise QuoteFormatError(
            f"成交時間應該是 {MATCH_TIME_DIGITS} 位數字（HHMMSSffffff），拿到 {text!r}"
        )
    try:
        clock = time(int(text[0:2]), int(text[2:4]), int(text[4:6]), int(text[6:12]))
    except ValueError as exc:
        raise QuoteFormatError(f"成交時間讀不懂：{text!r}") from exc
    ts = datetime.combine(received.date(), clock, tzinfo=TAIPEI)
    if ts - received > FUTURE_SLACK:
        ts -= timedelta(days=1)
    return ts


def _number(text: str, what: str) -> float:
    try:
        return float(text)
    except ValueError as exc:
        raise QuoteFormatError(f"{what}不是數字：{text!r}") from exc


def _best(prices: str, what: str) -> float | None:
    """五檔價格「42063,42062,…」的第一檔；0 或空的是沒有。"""
    first = prices.split(",", 1)[0].strip()
    if not first:
        return None
    value = _number(first, what)
    return value if value > 0 else None


def parse_mkt_all(values: Sequence[object], received: datetime) -> Quote:
    """OnGetMktAll 的參數（不含最後的 ReqType）→ 一次報價。欄位數不對、數字讀不懂都 raise。"""
    if len(values) != len(MKT_ALL_FIELDS):
        raise QuoteFormatError(
            f"OnGetMktAll 應該有 {len(MKT_ALL_FIELDS)} 個欄位，拿到 {len(values)} 個"
        )
    row = {name: str(value).strip() for name, value in zip(MKT_ALL_FIELDS, values, strict=True)}
    total = _number(row["total_qty"], "總量")
    qty = _number(row["match_qty"], "單量")
    return Quote(
        symbol=row["symbol"],
        ts=match_time(row["match_time"], received),
        price=_number(row["match_price"], "成交價"),
        qty=int(qty),
        total=int(total),
        bid=_best(row["bid_prices"], "買進第一檔"),
        ask=_best(row["ask_prices"], "賣出第一檔"),
    )


Row = tuple[datetime, float, int, float | None, float | None]


@dataclass
class TickMaker:
    """一連串報價 → 逐筆成交。只收一個商品；第一次報價只記住總量（之前成交了多少不知道），不出逐筆。"""

    symbol: str
    last_total: int | None = None

    def feed(self, quote: Quote) -> Row | None:
        """吃一次報價；有新的成交就回傳一筆（時間、成交價、口數、買價、賣價）。"""
        if quote.symbol != self.symbol:
            return None
        last, self.last_total = self.last_total, quote.total
        if last is None or quote.total <= last:
            # 總量變小＝換了一個盤（日盤↔夜盤從頭算），從這裡重新開始數
            return None
        if quote.price <= 0:
            raise QuoteFormatError(f"總量變大了但成交價是 {quote.price}：{quote}")
        return (quote.ts, quote.price, quote.total - last, quote.bid, quote.ask)


def _num(value: float | None) -> str:
    if value is None:
        return ""
    return str(int(value)) if value == int(value) else repr(float(value))


def row_line(row: Row) -> str:
    """一筆逐筆 → 檔案的一行（跟行情中繼同一個格式）。"""
    ts, price, size, bid, ask = row
    return f"{ts.isoformat(timespec='microseconds')},{_num(price)},{size},{_num(bid)},{_num(ask)}\n"


HEADER_LINE = ",".join(HEADER) + "\n"
