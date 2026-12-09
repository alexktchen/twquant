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
from autotrade.broker.base import BrokerEvent, Filled, PositionUnknown, Rejected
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
    LOGON_OK,
    SCOPE_CANCELLABLE,
    SCOPE_TODAY,
    STATUS_ALL,
    STATUS_WORKING,
    YuantaLink,
    YuantaLinkError,
)
from autotrade.config import YuantaConfig
from autotrade.model import (
    RESULT_FLAT,
    RESULT_FLATTENING,
    RESULT_LINK_DOWN,
    RESULT_STUCK,
    OrderRequest,
    Side,
    Tick,
)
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
    _last_price: float | None = None  # 最新成交價：市價單改限價送時用（market_limit_points）
    # 剛成交時元大的未平倉查詢還沒跟上（2026-12-07：成交後馬上查到 0 口，被當成帳對不上）：
    # 自己送的單成交了幾口記在 _net；查到的跟「一開始的部位＋_net」不一樣、而且剛成交，就等一下再查
    _net: int = 0
    _base: int | None = None
    _filled_at: datetime | None = None
    _raw_kept: bool = False  # 有部位時的未平倉原文留過一次了

    def submit(self, req: OrderRequest) -> str:
        """送出委託，回傳我們的委託編號。元大當下就拒絕的，下一次 on_tick 回報 Rejected。"""
        self._count += 1
        order_id = f"{ORDER_PREFIX}{self._count:06d}"
        fields = new_order(req, self.cfg, self.account, self._last_price)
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
        self._last_price = tick.price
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
        for event in events:
            if isinstance(event, Filled):
                self._net += event.fill.qty if event.fill.side is Side.BUY else -event.fill.qty
                self._filled_at = self.clock()
        for order_id in sorted(self._cancel_wanted):
            order_no = self.book.order_no(order_id)
            if order_no:
                self._cancel_wanted.discard(order_id)
                if order_id in self.book.working():
                    self._send_cancel(order_id, cancel_order(self._fields[order_id], order_no))
        return events

    def _query_position(self) -> int:
        try:
            _count, text = self.link.open_position(self.account, self.wait_s)
        except YuantaLinkError as exc:
            raise PositionUnknown(f"未平倉查詢沒有回來：{exc}") from exc
        try:
            lots = parse_open_lots(text)
        except YuantaFormatError as exc:
            # 例外裡的原文只有前 300 個字：整段留在紀錄裡，之後才有東西對格式
            self.say(f"{self.clock():%H:%M:%S}  未平倉查詢讀不懂，原文：{text}")
            raise PositionUnknown(str(exc)) from exc
        if lots != 0 and not self._raw_kept:
            self._raw_kept = True
            self.say(
                f"{self.clock():%H:%M:%S}  未平倉查詢第一次查到部位（{lots} 口），原文：{text}"
            )
        return lots

    def position(self) -> int:
        """元大的未平倉口數（多單正、空單負）。查不到、格式不對丟 PositionUnknown（引擎會停止進場、不結束）。

        剛成交（cfg.position_settle_s 秒內）而且查到的跟自己算的不一樣：每 position_settle_step_s 秒再查一次，
        到一樣或等滿為止。等滿還是不一樣就回元大的數字（那才是真的對不上）。
        """
        reading = self._query_position()
        if self._base is None:
            # 第一次查：還沒成交過就是一開始的部位；已經成交過（還沒查過）當成從 0 開始
            self._base = reading if self._net == 0 else 0
        expected = self._base + self._net
        waited = 0.0
        while (
            reading != expected
            and self._filled_at is not None
            and (self.clock() - self._filled_at).total_seconds() < self.cfg.position_settle_s
            and waited < self.cfg.position_settle_s
        ):
            self.link.wait(lambda: False, self.cfg.position_settle_step_s)
            waited += self.cfg.position_settle_step_s
            reading = self._query_position()
        if waited:
            self.say(
                f"{self.clock():%H:%M:%S}  剛成交，元大的部位晚了約 {waited:g} 秒才"
                + (
                    "跟上"
                    if reading == expected
                    else f"回 {reading} 口（自己算的是 {expected} 口）"
                )
            )
        if reading != expected:
            self._base = reading - self._net  # 以元大為準，之後照這個算
        return reading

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


@dataclass
class YuantaWatchBroker:
    """看門程式（A-020）的真單版：自己登入元大（跟真單交易程式是不同的程序、不同的登入，2026-12-04 實測可以並存），
    定時查實際部位；出事時刪掉掛著的單、用市價把部位平掉。

    部位不是每一輪都查：隔 check_s 秒查一次，而且**連續兩次查到一樣才算數**（剛成交的那幾秒，
    交易程式的帳與元大的回報可能差一點，不能因為那一下就平倉、停手）。查不到回 None（看門程式就不比對）。
    """

    link: YuantaLink
    cfg: YuantaConfig
    account: Account
    symbol: str
    credentials: tuple[str, str]
    host: str
    port: str
    logon_timeout_s: float
    wait_s: float
    check_s: float
    clock: Callable[[], datetime]
    say: Callable[[str], None] = print
    # 最新成交價（看門程式自己沒有行情，由外面給：讀逐筆檔的最後一行）；市價單改限價送時用
    last_price: Callable[[], float | None] = lambda: None
    _last_query: datetime | None = None
    _readings: list[int] = field(default_factory=list)

    def _ensure(self) -> None:
        """連線斷了（最後一個登入回報不是成功）就重新登入。"""
        logons = self.link.inbox.logons
        if logons and logons[-1].status == LOGON_OK:
            return
        user_id, password = self.credentials
        self.link.logon(user_id, password, self.host, self.port, self.logon_timeout_s)

    def position(self) -> int | None:
        """元大的未平倉口數（多單正、空單負）；連續兩次一樣才回，否則 None。"""
        now = self.clock()
        if self._last_query is not None and (now - self._last_query).total_seconds() < self.check_s:
            return self._stable()
        self._last_query = now
        try:
            self._ensure()
            lots = parse_open_lots(self.link.open_position(self.account, self.wait_s)[1])
        except (YuantaLinkError, YuantaFormatError) as exc:
            self.say(f"{now:%H:%M:%S} 看門程式：查不到元大的部位（{exc}），這一輪不比對")
            self._readings.clear()
            return None
        self._readings = [*self._readings[-1:], lots]
        return self._stable()

    def _stable(self) -> int | None:
        if len(self._readings) == 2 and self._readings[0] == self._readings[1]:
            return self._readings[1]
        return None

    def flatten(self, why: str) -> tuple[str, str]:
        """刪掉掛著的單、用市價把部位平掉，再查一次。做不到就在回傳的文字裡講。"""
        now = self.clock()
        self._readings.clear()
        try:
            self._ensure()
        except YuantaLinkError as exc:
            return RESULT_LINK_DOWN, f"連不上元大（{exc}），恢復後才能平倉；請到元大 App 確認"
        try:
            _count, text = self.link.orders(
                self.account, STATUS_WORKING, SCOPE_CANCELLABLE, self.wait_s
            )
            rows = parse_query_rows(text)
            for row in rows:
                order_no = row.get("Order_No", "").strip()
                if order_no:
                    self.link.send(_cancel_fields(self.account, row))
            lots = parse_open_lots(self.link.open_position(self.account, self.wait_s)[1])
            if lots == 0:
                return RESULT_FLAT, f"元大那邊沒有部位；掛著的單送了刪單 {len(rows)} 筆"
            # 多單賣出、空單買回（2026-12-07：空單被當成多單再賣一次）
            side = Side.SELL if lots > 0 else Side.BUY
            req = OrderRequest(
                ts=now, symbol=self.symbol, side=side, qty=abs(lots), reason=why, reduce_only=True
            )
            result = self.link.send(new_order(req, self.cfg, self.account, self.last_price()))
            if not result.ok:
                return RESULT_STUCK, (
                    f"平倉單被元大拒絕（{result.code} {result.message}）：手上還有 {lots} 口（負的是空單），請到元大 App 處理"
                )
            self.link.wait(lambda: bool(self.link.inbox.deals), self.wait_s)
            left = parse_open_lots(self.link.open_position(self.account, self.wait_s)[1])
        except (YuantaLinkError, YuantaFormatError) as exc:
            return RESULT_STUCK, f"平倉途中出錯（{exc}）：請到元大 App 確認部位與委託"
        if left == 0:
            return RESULT_FLAT, f"已用市價平掉 {abs(lots)} 口，元大那邊確認沒有部位了"
        return (
            RESULT_FLATTENING,
            f"已送市價平倉 {abs(lots)} 口，元大那邊還有 {left} 口：請到元大 App 確認",
        )


def _cancel_fields(account: Account, row: dict[str, str]) -> SendFields:
    """查詢結果的一筆掛單 → 刪單欄位。"""
    return SendFields(
        fcode=FCODE_CANCEL,
        commodity_type="0",
        branch=account.branch,
        account=account.number,
        sub_account=account.sub,
        order_no=row.get("Order_No", "").strip(),
        bs_code=row.get("Buys", "").strip(),
        fut_no=row.get("Symb", "").strip(),
        price="",
        qty="",
        offset="",
        price_type=row.get("O_Type", "").strip() or "L",
        order_cond="R",
    )
