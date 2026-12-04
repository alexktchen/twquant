"""元大券商（A-009 第二段）：照引擎的券商介面，真的把委託送到元大、讀回報、查部位。

**這一支會送出真的委託。** 現在沒有任何地方會建立它：設定檔 `[yuanta] dry_run = false` 照舊拒絕啟動，
要等使用者跑完 `yuanta-verify`（D-233）、照元大實際的回報格式核對過，才把開關打開（那時候另外接進交易程式）。

跟元件講話的是 `YuantaLink`（同一個程序裡，靠視窗訊息推進）：每一筆行情進來時先處理一次視窗訊息，再把新到的回報交給
`ReportBook` 轉成引擎看得懂的回報事件。

還沒實測、照文件推的地方（`yuanta-verify` 會問出來）：送單成功時的回傳碼、回報的原委託流水號就是送單拿到的那一個、
成交回報的口數是單筆、未平倉查詢有部位時的格式（這裡只拿總口數，而且只做多，所以總口數就是部位）。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Protocol

from autotrade.account import parse_open_lots
from autotrade.broker.base import BrokerEvent, Rejected
from autotrade.broker.yuanta import (
    REPORT_FIELDS,
    Account,
    ReportBook,
    SendFields,
    YuantaFormatError,
    cancel_order,
    describe,
    new_order,
)
from autotrade.broker.yuanta_link import (
    SCOPE_CANCELLABLE,
    SCOPE_TODAY,
    STATUS_ALL,
    STATUS_WORKING,
    YuantaLink,
    YuantaLinkError,
)
from autotrade.config import YuantaConfig
from autotrade.model import OrderRequest, Tick
from autotrade.yuanta_verify import parse_query_rows

ORDER_PREFIX = "Y"  # 我們自己的委託編號：Y000001
FOREIGN_PREFIX = "yuanta:"  # 不是我們送的委託：yuanta:<元大委託書號>
FCODE_CANCEL = "03"


@dataclass
class YuantaBroker:
    """元大期貨的券商。symbol 是帳上用的商品名（例 TMF）；wait_s 是查詢最多等幾秒。"""

    link: YuantaLink
    cfg: YuantaConfig
    account: Account
    symbol: str
    wait_s: float
    clock: Callable[[], datetime]
    say: Callable[[str], None] = print
    book: ReportBook = field(default_factory=ReportBook)
    _count: int = 0
    _fields: dict[str, SendFields] = field(default_factory=dict)
    _pending: list[BrokerEvent] = field(default_factory=list)
    _cancel_wanted: set[str] = field(default_factory=set)
    _foreign: dict[str, dict[str, str]] = field(default_factory=dict)
    _reports_seen: int = 0
    _deals_seen: int = 0

    def submit(self, req: OrderRequest) -> str:
        """送出委託，回傳我們的委託編號。元大當下就拒絕的，下一次 on_tick 回報 Rejected。"""
        self._count += 1
        order_id = f"{ORDER_PREFIX}{self._count:06d}"
        fields = new_order(req, self.cfg, self.account)
        self._fields[order_id] = fields
        result = self.link.send(fields)  # 這一行就是真的送出去；回傳值讀不懂會 raise，不猜
        self.say(
            f"{req.ts:%H:%M:%S}  送到元大：{describe(fields)}｜流水號 {result.seq or '（沒有）'}"
            f"、代碼 {result.code or '（空）'} {result.message}"
        )
        if not result.ok:
            self._pending.append(
                Rejected(
                    order_id, req.ts, f"元大當下就拒絕：{result.code} {result.message}".strip()
                )
            )
            return order_id
        self.book.sent(result.seq, order_id)
        return order_id

    def cancel(self, order_id: str) -> None:
        """要求刪單。還沒拿到委託書號就先記著，拿到的那一刻再送。"""
        if order_id.startswith(FOREIGN_PREFIX):
            self._cancel_foreign(order_id)
            return
        fields = self._fields.get(order_id)
        if fields is None:
            raise KeyError(f"沒有送過這張委託，刪不了：{order_id}")
        order_no = self.book.order_no(order_id)
        if not order_no:
            self._cancel_wanted.add(order_id)
            return
        self._send_cancel(order_id, cancel_order(fields, order_no))

    def _send_cancel(self, label: str, fields: SendFields) -> None:
        result = self.link.send(fields)
        self.say(
            f"{self.clock():%H:%M:%S}  刪單送到元大：{label} {describe(fields)}｜代碼 {result.code or '（空）'} {result.message}"
        )

    def _cancel_foreign(self, order_id: str) -> None:
        row = self._foreign.get(order_id)
        if row is None:
            raise KeyError(f"不認得的委託已經不在清單上：{order_id}")
        fields = SendFields(
            fcode=FCODE_CANCEL,
            commodity_type="0",
            branch=self.account.branch,
            account=self.account.number,
            sub_account=self.account.sub,
            order_no=row.get("Order_No", ""),
            bs_code=row.get("Buys", ""),
            fut_no=row.get("Symb", ""),
            price="",
            qty="",
            offset="",
            price_type=row.get("O_Type", "") or "L",
            order_cond="R",
        )
        self._send_cancel(order_id, fields)

    def on_tick(self, tick: Tick) -> list[BrokerEvent]:
        """處理視窗訊息，把這段時間到的回報轉成事件。"""
        return self._collect()

    def _collect(self) -> list[BrokerEvent]:
        self.link.wait(lambda: True, 0.0)  # 處理一輪視窗訊息：元件把收到的東西丟成事件
        inbox = self.link.inbox
        events, self._pending = self._pending, []
        for values in inbox.reports[self._reports_seen :]:
            events += self.book.on_report(values)
        self._reports_seen = len(inbox.reports)
        for values in inbox.deals[self._deals_seen :]:
            events += self.book.on_deal(values, self.symbol)
        self._deals_seen = len(inbox.deals)
        for order_id in sorted(self._cancel_wanted):
            order_no = self.book.order_no(order_id)
            if order_no:
                self._cancel_wanted.discard(order_id)
                if order_id in self.book.working():
                    self._send_cancel(order_id, cancel_order(self._fields[order_id], order_no))
        return events

    def position(self) -> int:
        """元大的未平倉總口數。只做多，所以總口數就是部位（帶正號）。查不到、格式不對都 raise。"""
        _count, text = self.link.open_position(self.account, self.wait_s)
        return parse_open_lots(text)

    def open_order_ids(self) -> frozenset[str]:
        """元大那邊還掛著（可以刪）的委託：我們的用我們的編號，不是我們送的用 yuanta:<委託書號>。"""
        _count, text = self.link.orders(
            self.account, STATUS_WORKING, SCOPE_CANCELLABLE, self.wait_s
        )
        ids: set[str] = set()
        for row in parse_query_rows(text):
            mine = self.book.order_id_of(row.get("Oseq_No", "").strip())
            if mine is not None:
                ids.add(mine)
                continue
            order_no = row.get("Order_No", "").strip()
            if not order_no:
                raise YuantaFormatError(f"委託查詢有一筆沒有委託書號：{row}")
            key = f"{FOREIGN_PREFIX}{order_no}"
            self._foreign[key] = row
            ids.add(key)
        return frozenset(ids)

    def resync(self) -> list[BrokerEvent]:
        """重連後補回報：先把元件已經丟出來的事件收完，再用「今天的委託」查詢補委託狀態。

        成交回報沒有補（文件的成交查詢還沒接）：漏掉的成交由引擎重連後的部位對帳抓到（對不上就停手、平倉）。
        """
        events = self._collect()
        _count, text = self.link.orders(self.account, STATUS_ALL, SCOPE_TODAY, self.wait_s)
        for row in parse_query_rows(text):
            if self.book.order_id_of(row.get("Oseq_No", "").strip()) is None:
                continue
            values = [row.get(name, "") for name in REPORT_FIELDS]
            events += self.book.on_report(values)
        return events


class LinkEngine(Protocol):
    """LinkWatch 會叫的引擎函式。"""

    def on_disconnect(self, now: datetime) -> None:
        """連線斷了。"""
        ...

    def on_reconnect(self, now: datetime) -> None:
        """連線恢復。"""
        ...


@dataclass
class LinkWatch:
    """盯著元大下單元件的連線：登入回報出現負的狀態（斷線）就叫引擎的 on_disconnect，
    之後每 retry_s 秒重新登入一次，登入成功叫 on_reconnect（引擎會補回報、比對委託與部位）。

    元件斷線時是不是用登入回報（OnLogonS）通知、狀態碼是不是 -1／-2，文件只列了代碼，還沒實測。
    """

    link: YuantaLink
    credentials: tuple[str, str]
    host: str
    port: str
    logon_timeout_s: float
    retry_s: float
    say: Callable[[str], None] = print
    up: bool = True
    _seen: int = 0
    _next_try: datetime | None = None

    def step(self, engine: LinkEngine, now: datetime) -> None:
        """每一圈叫一次。"""
        logons = self.link.inbox.logons
        fresh, self._seen = logons[self._seen :], len(logons)
        if self.up and any(item.status < 0 for item in fresh):
            self.up = False
            self._next_try = now
            self.say(f"{now:%H:%M:%S}  元大下單連線斷了：停止送單，{self.retry_s:g} 秒後重新登入")
            engine.on_disconnect(now)
        if self.up or self._next_try is None or now < self._next_try:
            return
        user_id, password = self.credentials
        try:
            self.link.logon(user_id, password, self.host, self.port, self.logon_timeout_s)
        except YuantaLinkError as exc:
            self._next_try = now + timedelta(seconds=self.retry_s)
            self.say(f"{now:%H:%M:%S}  重新登入元大失敗：{exc}；{self.retry_s:g} 秒後再試")
            return
        self._seen = len(self.link.inbox.logons)
        self.up = True
        self.say(f"{now:%H:%M:%S}  元大下單重新登入成功：補回報、比對委託與部位")
        engine.on_reconnect(now)
