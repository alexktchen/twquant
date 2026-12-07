"""元大期貨下單轉接的第一段（A-009）：組委託欄位、讀回報、乾跑。這一支不連元大、不送任何委託。

- 組單：把引擎想送的委託轉成元大 `SendOrderF` 要的 15 個欄位（文件「國內期權委託傳送」的順序）。
- 回報：把元大的委託回報（`OnOrdRptF`）、成交回報（`OnOrdMatF`）轉成引擎看得懂的回報事件。
- 乾跑（`ShadowBroker`）：包在模擬券商外面，每一筆委託、刪單都講一行「如果是真單會這樣送」，然後照常交給模擬券商。

真的呼叫元件送出去的那一段還沒寫：元大的測試主機一直連不到，照 D-222 的約定，測試環境沒通之前不寫對正式帳戶送單的程式。
文件沒寫清楚、要等連上元大實測才知道的地方，都標了「還沒實測」。
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime

from autotrade.broker.base import Ack, Broker, BrokerEvent, Cancelled, Filled, Rejected
from autotrade.config import YuantaConfig
from autotrade.model import TAIPEI, Fill, OrderRequest, Side, Tick, front_month_code

FCODE_NEW, FCODE_CANCEL = "01", "03"  # 功能別：委託、取消
FUTURES = "0"  # 商品別：期貨
BUY_SELL = {Side.BUY: "B", Side.SELL: "S"}
SIDE_TEXT = {Side.BUY: "買進", Side.SELL: "賣出"}
OFFSET_TEXT = {"": "新平倉自動", "0": "新倉", "1": "平倉", "2": "當沖"}
TYPE_TEXT = {"M": "市價", "P": "一定範圍市價", "L": "限價"}
COND_TEXT = {"R": "當日有效", "I": "立即成交否則取消", "F": "全部成交否則取消"}
# 委託回報的狀態代碼（文件「Ts_Code 對照表」）
TS_ACCEPTED = frozenset({"01", "04", "11"})  # 委託收到、委託成功、已撮合未成交
TS_REJECTED = frozenset({"05"})  # 委託失敗
TS_CANCELLED = frozenset({"07", "09"})  # 全部取消、部份成交剩餘已取消
TS_FILLED = frozenset({"06"})  # 全部成交：成交事件看成交回報，這裡只把委託標成結束
REPORT_FIELDS = [
    "Omkt",
    "Mktt",
    "Cmbf",
    "Statusc",
    "Ts_Code",
    "Ts_Msg",
    "Bhno",
    "Acno",
    "Suba",
    "Symb",
    "Scnam",
    "O_Kind",
    "O_Type",
    "Buys",
    "S_Buys",
    "O_Prc",
    "O_Qty",
    "Work_Qty",
    "Kill_Qty",
    "Deal_Qty",
    "Order_No",
    "T_Date",
    "O_Date",
    "O_Time",
    "O_Src",
    "O_Lin",
    "A_Prc",
    "Oseq_No",
    "Err_Code",
    "Err_Msg",
    "R_Time",
    "D_Flag",
]
DEAL_FIELDS = [
    "Omkt",
    "Buys",
    "Cmbf",
    "Bhno",
    "Acno",
    "Suba",
    "Symb",
    "Scnam",
    "O_Kind",
    "S_Buys",
    "O_Prc",
    "A_Prc",
    "O_Qty",
    "Deal_Qty",
    "T_Date",
    "D_Time",
    "Order_No",
    "O_Src",
    "O_Lin",
    "Oseq_No",
]


class YuantaFormatError(ValueError):
    """元大回來的東西跟文件寫的格式不一樣。"""


@dataclass(frozen=True)
class Account:
    """期貨帳號（登入後元件給的）。乾跑時還沒登入，三欄用說明文字代替。"""

    branch: str = "（分公司）"
    number: str = "（帳號）"
    sub: str = ""


@dataclass(frozen=True)
class SendFields:
    """`SendOrderF` 的 15 個欄位，照文件的順序。下單、刪單全部欄位都要帶。"""

    fcode: str
    commodity_type: str
    branch: str
    account: str
    sub_account: str
    order_no: str
    bs_code: str
    fut_no: str
    price: str
    qty: str
    offset: str
    price_type: str
    order_cond: str
    bs_code2: str = ""
    fut_no2: str = ""

    def args(self) -> tuple[str, ...]:
        """照順序排好、可以直接交給元件的參數。"""
        return (
            self.fcode,
            self.commodity_type,
            self.branch,
            self.account,
            self.sub_account,
            self.order_no,
            self.bs_code,
            self.fut_no,
            self.price,
            self.qty,
            self.offset,
            self.price_type,
            self.order_cond,
            self.bs_code2,
            self.fut_no2,
        )


def contract_code(product: str, day: date) -> str:
    """那一天近月的元大商品代碼，例：TMF、2026-12-03 → TMFL6（商品＋月份字母 A～L＋西元年末一碼）。

    文件的例子是大台（TXFD9）；微台的代碼跟換月的日子（結算日當天起用下個月）還沒向元大實測。
    """
    return front_month_code(product, day)


def _price(value: float) -> str:
    return str(int(value)) if value == int(value) else f"{value:.3f}".rstrip("0")


def new_order(
    req: OrderRequest, cfg: YuantaConfig, account: Account, last_price: float | None = None
) -> SendFields:
    """把引擎的一筆委託轉成元大的新單欄位。

    市價單：設了 market_limit_points 而且知道最新成交價，就改成限價（買進往上、賣出往下那麼多點，
    條件照 market_cond）；不然照 market_type 送、價格帶 0。
    """
    if req.limit_price is None and cfg.market_limit_points > 0 and last_price is not None:
        away = cfg.market_limit_points if req.side is Side.BUY else -cfg.market_limit_points
        limit = replace(req, limit_price=float(round(last_price + away)))  # reduce_only 跟著帶
        return replace(new_order(limit, cfg, account), order_cond=cfg.market_cond)
    market = req.limit_price is None
    return SendFields(
        fcode=FCODE_NEW,
        commodity_type=FUTURES,
        branch=account.branch,
        account=account.number,
        sub_account=account.sub,
        order_no="",
        bs_code=BUY_SELL[req.side],
        fut_no=contract_code(cfg.product, req.ts.date()),
        price="0" if req.limit_price is None else _price(req.limit_price),
        qty=str(req.qty),
        offset=cfg.close_offset if req.reduce_only and cfg.close_offset is not None else cfg.offset,
        price_type=cfg.market_type if market else "L",
        order_cond=cfg.market_cond if market else cfg.limit_cond,
    )


def cancel_order(sent: SendFields, order_no: str) -> SendFields:
    """刪單：跟原委託同一組欄位，功能別改成取消、帶委託書號、不帶口數。"""
    if not order_no:
        raise YuantaFormatError("刪單要有元大的委託書號（還沒收到委託回報之前刪不了）")
    return SendFields(**{**sent.__dict__, "fcode": FCODE_CANCEL, "order_no": order_no, "qty": ""})


def describe(fields: SendFields) -> str:
    """給人看的一行：這筆會怎麼送。"""
    if fields.fcode == FCODE_CANCEL:
        return f"刪單 {fields.fut_no} 委託書號 {fields.order_no}"
    side = SIDE_TEXT[Side.BUY if fields.bs_code == "B" else Side.SELL]
    price = "" if fields.price_type != "L" else f" {fields.price} 點"
    return (
        f"{side} {fields.fut_no} {fields.qty} 口，{TYPE_TEXT[fields.price_type]}{price}、"
        f"{COND_TEXT[fields.order_cond]}、{OFFSET_TEXT[fields.offset]}"
    )


@dataclass(frozen=True)
class SendResult:
    """`SendOrderF` 當下回傳的結果：「委託流水號|錯誤代碼|錯誤訊息」。"""

    seq: str
    code: str
    message: str

    @property
    def ok(self) -> bool:
        """有流水號、而且錯誤代碼是空的或全是 0。（成功時代碼實際長什麼樣還沒實測。）"""
        return bool(self.seq) and not self.code.strip("0")


def parse_send_result(text: str) -> SendResult:
    """拆開送單的回傳值。欄位數不對就 raise。"""
    parts = [part.strip() for part in text.split("|")]
    if len(parts) != 3:
        raise YuantaFormatError(f"送單回傳值應該是「流水號|錯誤代碼|錯誤訊息」，拿到 {text!r}")
    return SendResult(*parts)


def _named(names: Sequence[str], values: Sequence[str], what: str) -> dict[str, str]:
    if len(values) != len(names):
        raise YuantaFormatError(f"{what}應該有 {len(names)} 個欄位，拿到 {len(values)} 個")
    return {name: str(value).strip() for name, value in zip(names, values, strict=True)}


def _when(day: str, clock: str, what: str) -> datetime:
    try:
        return datetime.strptime(f"{day}{clock}", "%Y%m%d%H%M%S").replace(tzinfo=TAIPEI)
    except ValueError as exc:
        raise YuantaFormatError(f"{what}的日期時間讀不懂：{day!r} {clock!r}") from exc


@dataclass
class _Sent:
    order_id: str
    acked: bool = False
    order_no: str = ""
    done: bool = False


@dataclass
class ReportBook:
    """把元大的回報對回我們自己的委託編號。用送單時拿到的流水號認委託。

    不認得的流水號（別的地方下的單、或這支程式重開前送的）不丟例外，收在 strangers：
    要不要刪單、停手是引擎重連比對時的事（A-010 AC4）。
    """

    _by_seq: dict[str, _Sent] = field(default_factory=dict)
    strangers: list[dict[str, str]] = field(default_factory=list)

    def sent(self, seq: str, order_id: str) -> None:
        """登記一筆剛送出去的委託：元大的流水號 ↔ 我們的委託編號。"""
        if seq in self._by_seq:
            raise YuantaFormatError(f"元大的委託流水號重複：{seq}")
        self._by_seq[seq] = _Sent(order_id)

    def order_id_of(self, seq: str) -> str | None:
        """元大的流水號是哪一筆我們的委託；不認得回 None。"""
        sent = self._by_seq.get(seq)
        return None if sent is None else sent.order_id

    def working(self) -> frozenset[str]:
        """送出去、還沒有結果（被拒、全部取消）的委託。成交完的不在這裡算——由回報的已取消／全部成交決定。"""
        return frozenset(s.order_id for s in self._by_seq.values() if not s.done)

    def mark_done(self, order_id: str) -> None:
        """這一筆已經全部成交（由成交回報算出來的），不再算還在跑。"""
        for sent in self._by_seq.values():
            if sent.order_id == order_id:
                sent.done = True

    def order_no(self, order_id: str) -> str:
        """那筆委託的元大委託書號（刪單要用）；還沒收到委託回報是空字串。"""
        return next((s.order_no for s in self._by_seq.values() if s.order_id == order_id), "")

    def on_report(self, values: Sequence[str]) -> list[BrokerEvent]:
        """一筆委託回報 → 收到／被拒／已取消。成交不看這裡（看成交回報），同一件事只回一次。"""
        row = _named(REPORT_FIELDS, values, "委託回報")
        sent = self._by_seq.get(row["Oseq_No"])
        if sent is None:
            self.strangers.append(row)
            return []
        sent.order_no = row["Order_No"] or sent.order_no
        if sent.done:
            return []
        ts = _when(row["O_Date"], row["R_Time"] or row["O_Time"], "委託回報")
        code = row["Ts_Code"].zfill(2)
        if code in TS_REJECTED:
            sent.done = True
            reason = row["Err_Msg"] or row["Ts_Msg"] or f"元大拒絕（代碼 {row['Err_Code']}）"
            return [Rejected(sent.order_id, ts, reason)]
        events: list[BrokerEvent] = []
        if (code in TS_ACCEPTED or code in TS_CANCELLED) and not sent.acked:
            sent.acked = True
            events.append(Ack(sent.order_id, ts))
        if code in TS_CANCELLED:
            sent.done = True
            events.append(Cancelled(sent.order_id, ts))
        if code in TS_FILLED:
            sent.done = True
        return events

    def on_deal(self, values: Sequence[str], symbol: str) -> list[BrokerEvent]:
        """一筆成交回報 → 成交。symbol 是我們自己的商品名（帳上用的）。

        這裡把回報裡的「已成交量」當成這一筆成交的口數（不是累計）——文件沒寫清楚，還沒實測。
        """
        row = _named(DEAL_FIELDS, values, "成交回報")
        sent = self._by_seq.get(row["Oseq_No"])
        if sent is None:
            self.strangers.append(row)
            return []
        try:
            qty, price = int(row["Deal_Qty"]), float(row["A_Prc"])
            side = {"B": Side.BUY, "S": Side.SELL}[row["Buys"]]
        except (KeyError, ValueError) as exc:
            raise YuantaFormatError(f"成交回報的買賣別、口數或價格讀不懂：{row}") from exc
        ts = _when(row["T_Date"], row["D_Time"], "成交回報")
        events: list[BrokerEvent] = []
        if not sent.acked:  # 成交回報比委託回報先到：先補一筆「收到」，委託狀態才接得上
            sent.acked = True
            events.append(Ack(sent.order_id, ts))
        events.append(Filled(sent.order_id, Fill(ts, symbol, side, qty, price)))
        return events


class ShadowBroker:
    """乾跑：每一筆委託與刪單先講一行「真單會這樣送到元大」，再原封不動交給裡面的券商（模擬）。

    成交、部位、對帳全部是裡面那個券商的，所以模擬的結果一筆都不會變。**不會送出任何東西。**
    """

    def __init__(self, inner: Broker, cfg: YuantaConfig, say: Callable[[str], None]) -> None:
        self._inner, self._cfg, self._say = inner, cfg, say
        self._account = Account()
        self._fields: dict[str, SendFields] = {}

    def submit(self, req: OrderRequest) -> str:
        """講這筆會怎麼送，然後交給裡面的券商。"""
        fields = new_order(req, self._cfg, self._account)
        order_id = self._inner.submit(req)
        self._fields[order_id] = fields
        self._say(f"{req.ts:%H:%M:%S}  〔元大乾跑，沒有送出〕{describe(fields)}")
        return order_id

    def cancel(self, order_id: str) -> None:
        """講這筆刪單，然後交給裡面的券商。"""
        fields = self._fields.get(order_id)
        if fields is not None:
            self._say(f"〔元大乾跑，沒有送出〕刪單 {fields.fut_no}（{describe(fields)}）")
        self._inner.cancel(order_id)

    def on_tick(self, tick: Tick) -> list[BrokerEvent]:
        """照轉。"""
        return self._inner.on_tick(tick)

    def position(self) -> int:
        """照轉。"""
        return self._inner.position()

    def open_order_ids(self) -> frozenset[str]:
        """照轉。"""
        return self._inner.open_order_ids()

    def resync(self) -> list[BrokerEvent]:
        """照轉。"""
        return self._inner.resync()
