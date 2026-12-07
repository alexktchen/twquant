"""A-009 第一段：元大的委託欄位、回報解析與乾跑。全部不連元大、不送任何委託。"""

from __future__ import annotations

import tomllib
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path
from typing import Any

import pytest

from autotrade.broker.base import Ack, Cancelled, Filled, Rejected
from autotrade.broker.sim import SimBroker
from autotrade.broker.yuanta import (
    DEAL_FIELDS,
    REPORT_FIELDS,
    Account,
    ReportBook,
    ShadowBroker,
    YuantaFormatError,
    cancel_order,
    contract_code,
    describe,
    new_order,
    parse_send_result,
)
from autotrade.config import ConfigError, YuantaConfig, parse_config
from autotrade.model import TAIPEI, Fill, OrderRequest, Side
from autotrade.oms import OrderManager, OrderState
from test_a011_drill import FakeClock
from test_a014_runner import CONFIG_PATH, Rig, at, day_ticks, replay_fills, small_cfg

CFG = YuantaConfig(
    product="TMF", offset="", market_type="P", market_cond="I", limit_cond="R", dry_run=True
)
ME = Account("F00", "1234567", "")
SEQ = "2026120300000012A0EO"


def req(side: Side = Side.BUY, limit: float | None = None, qty: int = 1) -> OrderRequest:
    ts = datetime(2026, 12, 3, 9, 17, 0, tzinfo=TAIPEI)
    return OrderRequest(ts=ts, symbol="TMF", side=side, qty=qty, limit_price=limit)


def report(**changes: str) -> list[str]:
    row = dict.fromkeys(REPORT_FIELDS, "")
    row.update(
        Omkt="F", Statusc="0", Ts_Code="04", Symb="TMFL6", Buys="B", O_Qty="1", Work_Qty="1",
        Order_No="A0001", T_Date="20261203", O_Date="20261203", O_Time="091700",
        R_Time="091701", Oseq_No=SEQ,
    )  # fmt: skip
    row.update(changes)
    return [row[name] for name in REPORT_FIELDS]


def deal(**changes: str) -> list[str]:
    row = dict.fromkeys(DEAL_FIELDS, "")
    row.update(
        Omkt="F", Buys="B", Symb="TMFL6", A_Prc="27712", O_Qty="1", Deal_Qty="1",
        T_Date="20261203", D_Time="091702", Order_No="A0001", Oseq_No=SEQ,
    )  # fmt: skip
    row.update(changes)
    return [row[name] for name in DEAL_FIELDS]


# ---- AC1 組委託欄位


def test_ac1_a_market_order_carries_all_fifteen_fields_in_document_order() -> None:
    fields = new_order(req(), CFG, ME)
    assert fields.args() == (
        "01", "0", "F00", "1234567", "", "", "B", "TMFL6", "0", "1", "", "P", "I", "", "",
    )  # fmt: skip
    assert describe(fields) == "買進 TMFL6 1 口，一定範圍市價、立即成交否則取消、新平倉自動"


def test_ac1_a_limit_order_uses_the_limit_settings_and_price() -> None:
    cfg = replace(CFG, offset="2", market_type="M")
    fields = new_order(req(Side.SELL, limit=27650.0, qty=2), cfg, ME)
    assert (fields.bs_code, fields.price, fields.qty) == ("S", "27650", "2")
    assert (fields.price_type, fields.order_cond, fields.offset) == ("L", "R", "2")
    assert describe(fields) == "賣出 TMFL6 2 口，限價 27650 點、當日有效、當沖"
    assert new_order(req(), cfg, ME).price_type == "M"


def test_ac1_cancel_keeps_the_order_and_adds_the_broker_order_number() -> None:
    sent = new_order(req(), CFG, ME)
    gone = cancel_order(sent, "A0001")
    assert (gone.fcode, gone.order_no, gone.qty) == ("03", "A0001", "")
    assert (gone.fut_no, gone.bs_code, gone.account) == ("TMFL6", "B", "1234567")
    assert describe(gone) == "刪單 TMFL6 委託書號 A0001"
    with pytest.raises(YuantaFormatError, match="委託書號"):
        cancel_order(sent, "")


@pytest.mark.parametrize(
    ("day", "code"),
    [
        (date(2026, 12, 3), "TMFL6"),
        (date(2026, 12, 15), "TMFL6"),
        (date(2026, 12, 16), "TMFA7"),  # 結算日（第三個星期三）當天起用下個月，而且跨年
        (date(2027, 1, 4), "TMFA7"),
    ],
)
def test_ac1_contract_code_follows_the_front_month(day: date, code: str) -> None:
    assert contract_code("TMF", day) == code


# ---- AC2 送單當下的回傳值


def test_ac2_send_result_is_split_and_judged() -> None:
    assert parse_send_result(f"{SEQ}|00000|").ok
    assert parse_send_result(f"{SEQ}||").ok
    bad = parse_send_result("|E0012|委託價格超過漲跌停")
    assert not bad.ok and bad.message == "委託價格超過漲跌停"
    assert not parse_send_result(f"{SEQ}|E0012|錯誤").ok
    with pytest.raises(YuantaFormatError, match="流水號"):
        parse_send_result("OK")


# ---- AC3 回報 → 引擎的回報事件


def test_ac3_reports_become_ack_fill_in_order_and_each_only_once() -> None:
    book, oms = ReportBook(), OrderManager()
    oms.add("Y1", req())
    book.sent(SEQ, "Y1")
    events = [
        *book.on_report(report(Ts_Code="01")),
        *book.on_report(report(Ts_Code="04")),  # 同一件事（收到）第二次：不重複
        *book.on_deal(deal(), "TMF"),
        *book.on_report(
            report(Ts_Code="06", Work_Qty="0", Deal_Qty="1")
        ),  # 全部成交：成交回報已經講過
    ]
    assert [type(e) for e in events] == [Ack, Filled]
    fill = events[1].fill  # type: ignore[union-attr]
    assert fill == Fill(datetime(2026, 12, 3, 9, 17, 2, tzinfo=TAIPEI), "TMF", Side.BUY, 1, 27712.0)
    for event in events:
        oms.apply(event)
    assert oms.orders["Y1"].state is OrderState.FILLED
    assert book.order_no("Y1") == "A0001"


def test_ac3_a_fill_that_arrives_before_the_order_report_is_still_accepted() -> None:
    book = ReportBook()
    book.sent(SEQ, "Y1")
    events = book.on_deal(deal(), "TMF")
    assert [type(e) for e in events] == [Ack, Filled]
    assert book.on_report(report(Ts_Code="04")) == []  # 之後才到的「委託成功」不再重複


def test_ac3_partial_fill_then_the_rest_cancelled() -> None:
    book, oms = ReportBook(), OrderManager()
    oms.add("Y1", req(qty=3))
    book.sent(SEQ, "Y1")
    events = [
        *book.on_report(report(O_Qty="3")),
        *book.on_deal(deal(O_Qty="3", Deal_Qty="2"), "TMF"),
        *book.on_report(report(Ts_Code="09", O_Qty="3", Kill_Qty="1", Deal_Qty="2")),
        *book.on_report(report(Ts_Code="09", O_Qty="3", Kill_Qty="1", Deal_Qty="2")),
    ]
    assert [type(e) for e in events] == [Ack, Filled, Cancelled]
    for event in events:
        oms.apply(event)
    assert oms.orders["Y1"].state is OrderState.CANCELLED and oms.orders["Y1"].filled_qty == 2


def test_ac3_a_refused_order_carries_the_brokers_reason() -> None:
    book = ReportBook()
    book.sent(SEQ, "Y1")
    events = book.on_report(
        report(Ts_Code="05", Statusc="2", Err_Code="E101", Err_Msg="保證金不足")
    )
    assert events == [Rejected("Y1", datetime(2026, 12, 3, 9, 17, 1, tzinfo=TAIPEI), "保證金不足")]
    assert book.on_report(report(Ts_Code="05", Err_Msg="保證金不足")) == []


def test_ac3_orders_we_did_not_send_are_set_aside_not_raised() -> None:
    book = ReportBook()
    book.sent(SEQ, "Y1")
    assert book.on_report(report(Oseq_No="SOMEONE-ELSE")) == []
    assert book.on_deal(deal(Oseq_No="SOMEONE-ELSE"), "TMF") == []
    assert [row["Oseq_No"] for row in book.strangers] == ["SOMEONE-ELSE", "SOMEONE-ELSE"]


def test_ac3_anything_off_format_is_refused_loudly() -> None:
    book = ReportBook()
    book.sent(SEQ, "Y1")
    with pytest.raises(YuantaFormatError, match="重複"):
        book.sent(SEQ, "Y2")
    with pytest.raises(YuantaFormatError, match="32 個欄位"):
        book.on_report(report()[:-1])
    with pytest.raises(YuantaFormatError, match="日期時間"):
        book.on_deal(deal(D_Time="9:17"), "TMF")
    with pytest.raises(YuantaFormatError, match="讀不懂"):
        book.on_deal(deal(Deal_Qty="一"), "TMF")


# ---- AC4 乾跑：講一行，結果跟模擬一模一樣


def test_ac4_shadow_says_what_it_would_send_and_changes_nothing() -> None:
    cfg = small_cfg()
    said: list[str] = []
    shadow = ShadowBroker(SimBroker(cfg.sim), CFG, said.append)
    plain = SimBroker(cfg.sim)
    order = req()
    assert shadow.submit(order) == plain.submit(order)
    assert said == [
        "09:17:00  〔元大乾跑，沒有送出〕買進 TMFL6 1 口，一定範圍市價、立即成交否則取消、新平倉自動"
    ]
    tick = day_ticks(1)[0]
    late = replace(tick, ts=order.ts.replace(second=5))
    assert shadow.on_tick(late) == plain.on_tick(late)
    assert shadow.position() == plain.position() == 1
    assert shadow.open_order_ids() == plain.open_order_ids() == frozenset()
    assert shadow.resync() == []
    second = shadow.submit(req(Side.SELL, limit=99999.0))
    shadow.cancel(second)
    assert said[-1].startswith("〔元大乾跑，沒有送出〕刪單 TMFL6")
    assert [type(e) for e in shadow.on_tick(replace(late, ts=late.ts.replace(second=9)))] == [
        Cancelled
    ]


def test_ac4_the_trading_program_runs_a_day_in_dry_run_with_the_same_fills(tmp_path: Path) -> None:
    cfg = replace(small_cfg(), yuanta=CFG)
    rig = Rig(tmp_path, FakeClock(at(8, 44, 50)))
    out = rig.runner(cfg).run()
    assert out.reason == "closed" and out.fills == 2
    lines = [line for line in rig.said if "元大乾跑" in line]
    assert [line.split("〕", 1)[1].split("，", 1)[0] for line in lines] == [
        "買進 TMFK6 1 口",
        "賣出 TMFK6 1 口",
    ]
    quiet = Rig(tmp_path / "quiet", FakeClock(at(8, 44, 50)))
    (tmp_path / "quiet").mkdir()
    assert quiet.runner(replace(cfg, yuanta=None)).run().fills == 2
    assert not [line for line in quiet.said if "元大乾跑" in line]
    assert replay_fills(replace(cfg, yuanta=None), day_ticks()) == replay_fills(cfg, day_ticks())


# ---- AC5 設定檔


def test_ac5_the_shipped_config_is_dry_run_and_bad_values_are_refused() -> None:
    raw = tomllib.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    cfg = parse_config(raw).yuanta
    assert cfg is not None and cfg.dry_run and cfg.product == "TMF"

    def with_yuanta(**changes: object) -> dict[str, Any]:
        return {**raw, "yuanta": {**raw["yuanta"], **changes}}

    for changes, why in (
        ({"dry_run": False}, "只能用在真單"),  # 模擬設定檔不能真的送出（D-238）
        ({"dry_run": "yes"}, "true 或 false"),
        ({"market_cond": "R"}, "market_cond"),  # 元大規定市價不能用 ROD
        ({"market_type": "L"}, "market_type"),
        ({"offset": "9"}, "offset"),
        ({"limit_cond": "X"}, "limit_cond"),
        ({"product": "TMF L6"}, "product"),
    ):
        with pytest.raises(ConfigError, match=why):
            parse_config(with_yuanta(**changes))
    missing = {k: v for k, v in raw["yuanta"].items() if k != "offset"}
    with pytest.raises(ConfigError, match="offset"):
        parse_config({**raw, "yuanta": missing})
    assert parse_config({k: v for k, v in raw.items() if k != "yuanta"}).yuanta is None


def test_ac2_a_market_order_can_go_out_as_a_limit_near_the_last_price() -> None:
    """2026-12-07：元大把價格 0 的一定範圍市價單退回「價格輸入錯誤」。"""
    from dataclasses import replace as _replace

    cfg = _replace(CFG, market_limit_points=30.0)
    buy = new_order(req(), cfg, ME, 39585.0)
    assert (buy.price_type, buy.price, buy.order_cond) == ("L", "39615", cfg.market_cond)
    sell = new_order(req(Side.SELL), cfg, ME, 39585.4)
    assert (sell.price_type, sell.price, sell.order_cond) == ("L", "39555", cfg.market_cond)
    # 不知道最新成交價、或沒有設：照原本的市價送
    assert new_order(req(), cfg, ME).price_type == cfg.market_type
    assert new_order(req(), CFG, ME, 39585.0).price == "0"
    # 本來就是限價的不動
    kept = new_order(req(Side.SELL, limit=27650.0), cfg, ME, 39585.0)
    assert (kept.price, kept.order_cond) == ("27650", cfg.limit_cond)


def test_ac2_the_last_recorded_price_comes_from_the_tick_files_last_whole_line(
    tmp_path: Path,
) -> None:
    from autotrade.cli import last_recorded_price

    ticks = tmp_path / "ticks.csv"
    assert last_recorded_price(ticks) is None  # 檔案不在
    ticks.write_text("t,price,size,bid,ask\n", encoding="utf-8")
    assert last_recorded_price(ticks) is None  # 只有欄位名稱
    ticks.write_text(
        "t,price,size,bid,ask\n2026-12-07T09:39:23+08:00,39580,1,39574,39581\n"
        "2026-12-07T09:39:24+08:00,39585,1,39574,39581\n2026-12-07T09:39:25+08:00,395",
        encoding="utf-8",
    )
    assert last_recorded_price(ticks) == 39585.0  # 寫到一半的那一行不算


def test_ac2_orders_that_only_reduce_go_out_marked_as_closing() -> None:
    """2026-12-07：多送的一張平倉單因為新平倉是「自動」，變成新開的空單。"""
    from dataclasses import replace as _replace

    cfg = _replace(CFG, close_offset="1")
    closing = _replace(req(Side.SELL), reduce_only=True)
    assert new_order(closing, cfg, ME).offset == "1"
    assert new_order(req(), cfg, ME).offset == cfg.offset  # 進場單照原本的
    assert new_order(closing, CFG, ME).offset == CFG.offset  # 沒設 close_offset：照原本的
    assert new_order(closing, _replace(cfg, market_limit_points=30.0), ME, 39585.0).offset == "1"
