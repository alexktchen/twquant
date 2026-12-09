"""A-009 第二段：元大券商（真的送單的那一支）。全部用假的元件，不連元大、不送任何委託。"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Any

import pytest

from autotrade.broker.base import (
    Ack,
    Broker,
    Cancelled,
    Filled,
    PositionUnknown,
    Rejected,
)
from autotrade.broker.yuanta import Account, YuantaFormatError
from autotrade.broker.yuanta_link import Inbox, YuantaLink
from autotrade.broker.yuanta_live import FOREIGN_PREFIX, YuantaBroker
from autotrade.model import TAIPEI, OrderRequest, Side, Tick
from test_a009_yuanta import CFG, deal, report

NOW = datetime(2026, 12, 4, 9, 30, 0, tzinfo=TAIPEI)
ME = Account("F00", "9808900", "")
SEQ1, SEQ2 = "2026120400000001A0EO", "2026120400000002A0EO"
EMPTY_POSITION = "RETC=00000|TIME=093000|EMSG=查無資料 (0)|TOTAL_OFF_POSITION=0"


class FakeOrdControl:
    """假的下單元件：送單照劇本回話；回報要等有人處理視窗訊息才到（跟真的一樣）。"""

    def __init__(self, inbox: Inbox) -> None:
        self.inbox = inbox
        self.sent: list[tuple[str, ...]] = []
        self.answers = [f"{SEQ1}|0000|", f"{SEQ2}|0000|", "x|0000|", "y|0000|"]
        self.pending: list[Callable[[], None]] = []
        self.working = ""
        self.today = ""
        self.position = EMPTY_POSITION

    def SetLog(self, enable: int) -> None:
        pass

    def SetFutOrdConnection(self, user_id: str, password: str, host: str, port: str) -> int:
        raise AssertionError("這裡的測試不登入")

    def DoLogout(self) -> None:
        pass

    def SendOrderF(self, *fields: str) -> str:
        self.sent.append(fields)
        return self.answers.pop(0)

    def ReportQuery(
        self, func: str, bhno: str, acno: str, suba: str, stus: str, kind: str, cflg: str
    ) -> int:
        text = self.working if (stus, cflg) == ("1", "0") else self.today
        self.pending.append(lambda: self.inbox.OnReportQuery(None, text.count("Omkt="), text))
        return 100

    def UserDefinsFunc(self, params: str, work_id: str) -> int:
        self.pending.append(
            lambda: self.inbox.OnUserDefinsFuncResult(None, 1, self.position, work_id)
        )
        return 100

    def later(self, fn: Callable[[], None]) -> None:
        self.pending.append(fn)


def make() -> tuple[YuantaBroker, FakeOrdControl, list[str]]:
    inbox = Inbox()
    control = FakeOrdControl(inbox)

    def pump(done: Callable[[], bool], timeout_s: float) -> bool:
        while control.pending:  # 處理一輪：把已經到的訊息都丟成事件
            control.pending.pop(0)()
        return done()

    said: list[str] = []
    link = YuantaLink(control, inbox, pump)
    broker = YuantaBroker(link, CFG, ME, "TMF", 20.0, lambda: NOW, said.append)
    return broker, control, said


def buy(limit: float | None = None) -> OrderRequest:
    return OrderRequest(ts=NOW, symbol="TMF", side=Side.BUY, qty=1, limit_price=limit)


TICK = Tick(NOW, 41300.0, 1, 41299.0, 41300.0)


def test_ac6_it_is_a_broker_the_engine_can_use() -> None:
    broker, _, _ = make()
    as_broker: Broker = broker  # 型別檢查守著介面
    assert as_broker is broker


def test_ac6_a_market_order_is_sent_acked_and_filled() -> None:
    broker, control, said = make()
    order_id = broker.submit(buy())
    assert order_id == "Y000001"
    assert control.sent[0][:9] == ("01", "0", "F00", "9808900", "", "", "B", "TMFL6", "0")
    assert "送到元大：買進 TMFL6 1 口" in said[0]
    assert broker.on_tick(TICK) == []  # 回報還沒到
    control.later(lambda: control.inbox.OnOrdRptF(None, *report(Oseq_No=SEQ1, Symb="TMFL6")))
    control.later(lambda: control.inbox.OnOrdMatF(None, *deal(Oseq_No=SEQ1, A_Prc="41300")))
    events = broker.on_tick(TICK)
    assert [type(e) for e in events] == [Ack, Filled]
    fill = events[1]
    assert isinstance(fill, Filled) and (fill.order_id, fill.fill.price, fill.fill.qty) == (
        "Y000001",
        41300.0,
        1,
    )
    control.later(lambda: control.inbox.OnOrdRptF(None, *report(Oseq_No=SEQ1, Ts_Code="06")))
    broker.on_tick(TICK)
    assert broker.book.working() == frozenset()


def test_ac6_refused_on_the_spot_comes_back_as_rejected() -> None:
    broker, control, _ = make()
    control.answers = ["|9999|保證金不足"]
    order_id = broker.submit(buy())
    events = broker.on_tick(TICK)
    assert events == [Rejected(order_id, NOW, "元大當下就拒絕：9999 保證金不足")]
    control.answers = ["garbage"]
    with pytest.raises(YuantaFormatError):  # 讀不懂就停，不猜有沒有送出去
        broker.submit(buy())


def test_ac6_a_cancel_waits_for_the_order_number_then_goes_out() -> None:
    broker, control, _ = make()
    order_id = broker.submit(buy(41000.0))
    broker.cancel(order_id)  # 還沒有委託書號
    assert len(control.sent) == 1
    control.later(lambda: control.inbox.OnOrdRptF(None, *report(Oseq_No=SEQ1, Order_No="A0001")))
    assert [type(e) for e in broker.on_tick(TICK)] == [Ack]
    assert control.sent[1][0] == "03" and control.sent[1][5] == "A0001" and control.sent[1][9] == ""
    control.later(lambda: control.inbox.OnOrdRptF(None, *report(Oseq_No=SEQ1, Ts_Code="07")))
    assert [type(e) for e in broker.on_tick(TICK)] == [Cancelled]
    broker.cancel(order_id)  # 已經結束的委託：拿得到書號就照送（元大會回拒絕，引擎不受影響）
    assert len(control.sent) == 3


def test_ac6_position_and_working_orders_come_from_the_queries() -> None:
    broker, control, _ = make()
    assert broker.position() == 0
    control.position = "RETC=00000|EMSG=查詢完成|TOTAL_OFF_POSITION=1|BS=B|OFF_POSITION=1"
    assert broker.position() == 1
    mine = broker.submit(buy(41000.0))
    control.working = (
        f"Omkt=F|Symb=TMFL6|Buys=B|O_Prc=41000|O_Qty=1|Order_No=A0001|Oseq_No={SEQ1}|"
        "Omkt=F|Symb=TMFL6|Buys=S|O_Prc=45000|O_Qty=1|Order_No=B0002|Oseq_No=someone-else"
    )
    ids = broker.open_order_ids()
    assert ids == frozenset({mine, f"{FOREIGN_PREFIX}B0002"})
    broker.cancel(f"{FOREIGN_PREFIX}B0002")
    assert (
        control.sent[-1][0] == "03"
        and control.sent[-1][5] == "B0002"
        and control.sent[-1][6] == "S"
    )
    control.working = "Omkt=F|Symb=TMFL6|Order_No=|Oseq_No=x"
    with pytest.raises(YuantaFormatError, match="沒有委託書號"):
        broker.open_order_ids()


def test_ac6_resync_fills_in_order_states_missed_while_disconnected() -> None:
    broker, control, _ = make()
    order_id = broker.submit(buy(41000.0))
    control.today = (
        f"Omkt=F|Mktt=0|Cmbf=1|Statusc=0|Ts_Code=07|Ts_Msg=全部取消|Symb=TMFL6|Buys=B|O_Prc=41000|O_Qty=1|"
        f"Order_No=A0001|O_Date=20261204|O_Time=093001|R_Time=093002|Oseq_No={SEQ1}|"
        "Omkt=F|Ts_Code=04|Order_No=Z0009|O_Date=20261204|O_Time=080000|Oseq_No=not-ours"
    )
    events = broker.resync()
    assert [type(e) for e in events] == [Ack, Cancelled]
    assert all(e.order_id == order_id for e in events if isinstance(e, Ack | Cancelled))
    assert broker.resync() == []  # 同一件事只回一次


def test_ac6_the_sim_settings_can_never_send() -> None:
    import tomllib

    from autotrade.config import ConfigError, parse_config
    from test_a014_runner import CONFIG_PATH

    raw: dict[str, Any] = tomllib.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    # 真的送出只放在真單設定檔；要不要用它，由使用者在桌面程式的「真單送出」開關決定（D-238）
    with pytest.raises(ConfigError, match="只能用在真單"):
        parse_config({**raw, "yuanta": {**raw["yuanta"], "dry_run": False}})


# ---- AC7 連線看守、真單交易程式、agent


class FakeEngine:
    def __init__(self) -> None:
        self.calls: list[tuple[str, datetime]] = []

    def on_disconnect(self, now: datetime) -> None:
        self.calls.append(("down", now))

    def on_reconnect(self, now: datetime) -> None:
        self.calls.append(("up", now))


def test_ac7_a_dropped_link_stops_sending_and_a_new_logon_resyncs() -> None:
    from datetime import timedelta

    from autotrade.broker.yuanta_link import Logon
    from autotrade.broker.yuanta_live import LinkWatch

    broker, control, _ = make()
    link = broker.link
    tries: list[str] = []

    def logon(user_id: str, password: str, host: str, port: str) -> int:
        tries.append(host)
        status = 2 if len(tries) > 1 else 5  # 第一次重新登入失敗、第二次成功
        control.later(lambda: link.inbox.OnLogonS(None, status, "2-F00-9808900- -某人", "C", "0"))
        return 3

    control.SetFutOrdConnection = logon  # type: ignore[method-assign]
    watch = LinkWatch(link, ("A123456789", "pw"), "h", "443", 5.0, 60.0, lambda _t: None)
    engine = FakeEngine()
    watch.step(engine, NOW)
    assert engine.calls == [] and watch.up
    link.inbox.logons.append(Logon(-1, (), False, ""))  # 元件說斷線了
    watch.step(engine, NOW)
    assert engine.calls == [("down", NOW)] and not watch.up
    assert tries == ["h"]  # 斷線當下就試一次，這次被拒
    watch.step(engine, NOW + timedelta(seconds=30))
    assert tries == ["h"]  # 還沒到下一次
    later = NOW + timedelta(seconds=61)
    watch.step(engine, later)
    assert engine.calls == [("down", NOW), ("up", later)] and watch.up


def test_ac7_the_shipped_live_settings_load_and_match_the_sim_ones() -> None:
    import tomllib
    from pathlib import Path

    from autotrade.config import ConfigError, parse_config

    live = Path(__file__).parents[1] / "configs" / "tmf_live.toml"
    raw: dict[str, Any] = tomllib.loads(live.read_text(encoding="utf-8"))
    assert raw["mode"] == "live" and raw["yuanta"]["dry_run"] is False
    assert raw["risk"]["position_stop_loss_twd"] == 3000.0  # 使用者 2026-12-04 定的
    cfg = parse_config(
        raw
    )  # D-238：程式不再擋；要不要用由 launch.toml 的 live_config（桌面程式的開關）決定
    assert cfg.mode == "live" and cfg.yuanta is not None and not cfg.yuanta.dry_run
    with pytest.raises(ConfigError, match="只能用在真單"):
        parse_config({**raw, "mode": "sim"})
    sim = tomllib.loads((live.parent / "tmf_sim.toml").read_text(encoding="utf-8"))
    for section in ("risk", "session", "momentum", "contract", "agent", "control", "watchdog"):
        assert raw[section] == sim[section], section  # 兩份只差 mode 與 dry_run


def test_ac7_the_agent_runs_the_live_trader_in_its_own_folder(tmp_path: Any) -> None:
    import tomllib
    from datetime import date, time
    from pathlib import Path

    from autotrade.agent import LIVE_DIR, YUANTA_TICKS_NAME, AgentSetup, day_plan
    from autotrade.config import parse_config
    from test_a014_runner import CONFIG_PATH

    cfg = parse_config(tomllib.loads(CONFIG_PATH.read_text(encoding="utf-8")))
    assert cfg.agent is not None
    live_conf = Path("C:/x/tmf_live.toml")
    setup = AgentSetup(
        "py", CONFIG_PATH, tmp_path, "momentum", "sim", "DSN", "TICKS",
        env_file=Path("C:/x/.env"), quote_exe=Path("C:/x/twquant-quote.exe"), live_config=live_conf,
    )  # fmt: skip
    plan = day_plan(setup, cfg.agent, time(13, 45), date(2026, 12, 4))
    names = [c.name for c in plan.children]
    assert "relay_live" in names and "run_live" in names
    run = next(c for c in plan.children if c.name == "run_live")
    folder = plan.folder / LIVE_DIR
    assert run.args[run.args.index("--config") + 1] == str(live_conf)
    assert run.args[run.args.index("--dir") + 1] == str(folder)
    assert run.args[run.args.index("--ticks-file") + 1] == str(plan.folder / YUANTA_TICKS_NAME)
    assert run.args[run.args.index("--env-file") + 1] == str(Path("C:/x/.env"))
    relay = next(c for c in plan.children if c.name == "relay_live")
    assert relay.args[relay.args.index("--consumer") + 1] == "live" and "--bus" in relay.args
    plain = day_plan(
        AgentSetup("py", CONFIG_PATH, tmp_path, "none", "sim", "DSN", "TICKS"),
        cfg.agent,
        time(13, 45),
        date(2026, 12, 4),
    )
    assert not {"relay_live", "run_live"} & {c.name for c in plain.children}


def test_ac7_the_agent_will_not_start_when_live_config_is_not_a_live_file(
    tmp_path: Any, monkeypatch: Any
) -> None:

    from autotrade import cli
    from autotrade.config import ConfigError
    from test_a014_runner import CONFIG_PATH

    quote = tmp_path / "q.exe"
    quote.write_text("x", encoding="utf-8")
    monkeypatch.setattr(
        cli, "run_supervisor", lambda supervisor: (_ for _ in ()).throw(AssertionError("不該開"))
    )
    with pytest.raises(ConfigError, match="不是真單設定檔"):  # 指錯成模擬那一份
        cli.run_agent(
            CONFIG_PATH, tmp_path, "none", None, "DSN", "TICKS", None, None, None,
            quote_exe=quote, live_config=CONFIG_PATH,
        )  # fmt: skip


# ---- AC8 看門程式的真單版


def watch_for() -> tuple[Any, FakeOrdControl, list[datetime]]:
    from autotrade.broker.yuanta_link import Logon
    from autotrade.broker.yuanta_live import YuantaWatchBroker

    broker, control, _ = make()
    link = broker.link
    link.inbox.logons.append(Logon(2, (ME,), True, "0"))  # 已經登入
    times = [NOW]
    watch = YuantaWatchBroker(
        link, CFG, ME, "TMF", ("A123456789", "pw"), "h", "443", 5.0, 20.0, 15.0,
        lambda: times[-1], lambda _t: None,
    )  # fmt: skip
    return watch, control, times


def test_ac8_the_broker_position_counts_only_after_two_equal_readings() -> None:
    from datetime import timedelta

    watch, control, times = watch_for()
    control.position = "RETC=00000|EMSG=查詢完成|TOTAL_OFF_POSITION=1|BS=B|OFF_POSITION=1"
    assert watch.position() is None  # 第一次：還不算數
    times.append(NOW + timedelta(seconds=5))
    assert watch.position() is None  # 還沒到下一次查詢
    times.append(NOW + timedelta(seconds=16))
    assert watch.position() == 1  # 連續兩次都是 1
    control.position = "RETC=00000|EMSG=查無資料 (0)|TOTAL_OFF_POSITION=0"
    times.append(NOW + timedelta(seconds=32))
    assert watch.position() is None  # 剛變：等下一次確認
    times.append(NOW + timedelta(seconds=48))
    assert watch.position() == 0


def test_ac8_flatten_cancels_working_orders_and_sells_at_market() -> None:
    from autotrade.model import RESULT_FLAT

    watch, control, _ = watch_for()
    control.working = (
        "Omkt=F|Symb=TMFL6|Buys=B|O_Prc=41000|O_Qty=1|O_Type=L|Order_No=A0001|Oseq_No=x"
    )
    positions = iter(
        [
            "RETC=00000|EMSG=查詢完成|TOTAL_OFF_POSITION=1|BS=B|OFF_POSITION=1",
            "RETC=00000|EMSG=查無資料 (0)|TOTAL_OFF_POSITION=0",
        ]
    )

    def position_answer(params: str, work_id: str) -> int:
        text = next(positions)
        control.later(lambda: control.inbox.OnUserDefinsFuncResult(None, 1, text, work_id))
        return 100

    control.UserDefinsFunc = position_answer  # type: ignore[method-assign]
    code, did = watch.flatten("盤中行情停住了")
    cancel, sell = control.sent
    assert (cancel[0], cancel[5]) == ("03", "A0001")
    assert (sell[0], sell[6], sell[7], sell[9], sell[11]) == ("01", "S", "TMFL6", "1", "P")
    assert code == RESULT_FLAT and "平掉 1 口" in did


def test_ac8_flatten_when_already_flat_or_refused_or_disconnected() -> None:
    from autotrade.broker.yuanta_link import Logon
    from autotrade.model import RESULT_FLAT, RESULT_LINK_DOWN, RESULT_STUCK

    watch, control, _ = watch_for()
    assert watch.flatten("x")[0] == RESULT_FLAT and control.sent == []
    control.position = "RETC=00000|EMSG=查詢完成|TOTAL_OFF_POSITION=1|BS=B|OFF_POSITION=1"
    control.answers = ["|9999|保證金不足"]
    code, did = watch.flatten("x")
    assert code == RESULT_STUCK and "被元大拒絕" in did and "元大 App" in did
    control.inbox.logons.append(Logon(-1, (), False, ""))  # 斷線了，重新登入也失敗

    def refused(user_id: str, password: str, host: str, port: str) -> int:
        control.later(lambda: control.inbox.OnLogonS(None, -2, "", "", ""))
        return 3

    control.SetFutOrdConnection = refused  # type: ignore[method-assign]
    assert watch.flatten("x")[0] == RESULT_LINK_DOWN


def test_ac8_the_agent_adds_a_live_watchdog_that_shares_the_stop_folder(tmp_path: Any) -> None:
    import tomllib
    from datetime import date, time
    from pathlib import Path

    from autotrade.agent import LIVE_DIR, WATCHDOG_DIR, AgentSetup, day_plan
    from autotrade.config import parse_config
    from test_a014_runner import CONFIG_PATH

    cfg = parse_config(tomllib.loads(CONFIG_PATH.read_text(encoding="utf-8")))
    assert cfg.agent is not None
    setup = AgentSetup(
        "py", CONFIG_PATH, tmp_path, "momentum", "sim", "DSN", "TICKS",
        env_file=Path("C:/x/.env"), quote_exe=Path("C:/x/q.exe"), live_config=Path("C:/x/live.toml"),
    )  # fmt: skip
    plan = day_plan(setup, cfg.agent, time(13, 45), date(2026, 12, 4))
    dog = next(c for c in plan.children if c.name == "watchdog_live")
    assert dog.args[dog.args.index("--dir") + 1] == str(plan.folder / LIVE_DIR)
    assert dog.args[dog.args.index("--control-dir") + 1] == str(plan.folder / WATCHDOG_DIR)
    assert dog.args[dog.args.index("--env-file") + 1] == str(Path("C:/x/.env"))


# ---- AC9 元大同時最多兩條登入（2026-12-04 實測）


def test_ac9_with_live_on_the_balance_rides_on_the_live_watchdogs_login(tmp_path: Any) -> None:
    import tomllib
    from datetime import date, time
    from pathlib import Path

    from autotrade.account import ACCOUNT_NAME
    from autotrade.agent import AgentSetup, day_plan
    from autotrade.config import parse_config
    from test_a014_runner import CONFIG_PATH

    cfg = parse_config(tomllib.loads(CONFIG_PATH.read_text(encoding="utf-8")))
    assert cfg.agent is not None
    base = {"env_file": Path("C:/x/.env"), "quote_exe": Path("C:/x/q.exe"), "account": True}
    live = day_plan(
        AgentSetup("py", CONFIG_PATH, tmp_path, "none", "sim", "DSN", "TICKS", live_config=Path("C:/x/l.toml"), **base),  # type: ignore[arg-type]
        cfg.agent, time(13, 45), date(2026, 12, 4),
    )  # fmt: skip
    names = [c.name for c in live.children]
    assert "account" not in names  # 不另外登入
    dog = next(c for c in live.children if c.name == "watchdog_live")
    assert dog.args[dog.args.index("--account-out") + 1] == str(live.folder / ACCOUNT_NAME)
    sim = day_plan(
        AgentSetup("py", CONFIG_PATH, tmp_path, "none", "sim", "DSN", "TICKS", **base),  # type: ignore[arg-type]
        cfg.agent, time(13, 45), date(2026, 12, 4),
    )  # fmt: skip
    assert "account" in [c.name for c in sim.children]


def test_ac9_the_shared_balance_query_does_not_log_in_or_out(tmp_path: Any) -> None:
    import json

    from autotrade.account_loop import AccountWatch
    from autotrade.config import AccountConfig

    broker, control, _ = make()
    equity = (
        "RETC=00000|EMSG=查詢完成|EQUITY=40000|CANUSE_MARGIN=40000|CANDRAW_MARGIN=40000|ALL_IM=0|ALL_MM=0|"
        "ALL_RISK_RATE=0|FLOAT_MARGIN=0|GRANTAL=0|COMMISSION_ALL=0|TAX_RATE=0|BALANCE=40000|CALL_MARGIN=0|ORDER_IM=0"
    )
    answers = iter([equity, EMPTY_POSITION])

    def answer(params: str, work_id: str) -> int:
        text = next(answers)
        control.later(lambda: control.inbox.OnUserDefinsFuncResult(None, 1, text, work_id))
        return 100

    control.UserDefinsFunc = answer  # type: ignore[method-assign]
    control.SetFutOrdConnection = lambda *a: (_ for _ in ()).throw(AssertionError("不該登入"))  # type: ignore[method-assign]
    out = tmp_path / "account.json"
    watch = AccountWatch(
        broker.link, AccountConfig("h", "443", 300.0, 30.0, 20.0), ("A", "B"), out, lambda: NOW,
        account=ME, shared=True,
    )  # fmt: skip
    assert watch.step() is None
    snap = json.loads(out.read_text(encoding="utf-8"))
    assert snap["ok"] and snap["numbers"]["equity"] == 40000.0 and snap["open_lots"] == 0


def test_ac6_right_after_a_fill_the_position_query_is_given_time_to_catch_up() -> None:
    """2026-12-07：成交後馬上查，元大還回 0 口，被當成帳對不上而停手。"""
    from dataclasses import replace as _replace

    broker, control, said = make()
    broker.cfg = _replace(CFG, position_settle_s=20.0, position_settle_step_s=1.0)
    assert broker.position() == 0  # 一開始沒有部位
    broker.submit(buy())
    control.later(lambda: control.inbox.OnOrdMatF(None, *deal(Oseq_No=SEQ1)))
    assert any(isinstance(e, Filled) for e in broker.on_tick(TICK))
    held = "RETC=00000|EMSG=查詢完成|TOTAL_OFF_POSITION=1|BS=B|OFF_POSITION=1"
    asked = {"n": 0}
    plain = control.UserDefinsFunc

    def slow(params: str, work_id: str) -> int:
        asked["n"] += 1
        control.position = held if asked["n"] >= 3 else EMPTY_POSITION  # 第三次才跟上
        return plain(params, work_id)

    control.UserDefinsFunc = slow  # type: ignore[method-assign]
    assert broker.position() == 1 and asked["n"] == 3
    assert any("元大的部位晚了" in line and "跟上" in line for line in said)
    # 不是剛成交（例如人在 App 平掉了）：不等，直接回元大的數字，之後以它為準
    control.UserDefinsFunc = plain  # type: ignore[method-assign]
    control.position = EMPTY_POSITION
    broker._filled_at = None
    assert broker.position() == 0
    assert broker.position() == 0


def test_ac8_the_watchdog_buys_back_a_short_instead_of_selling_again() -> None:
    watch, control, _times = watch_for()
    control.position = "RETC=00000|EMSG=查詢完成|TOTAL_OFF_POSITION=1|BS=S|OFF_POSITION=1"
    watch.flatten("測試")
    assert control.sent[-1][6] == "B"  # 第 7 欄是買賣別：空單要買回


HELD_LONG = (  # 2026-12-09 真單買進 1 口之後元大回的原文（紀錄只留前 300 個字）
    "RETC=00000|TIME=091715|EMSG=查詢完成 (1)|TOTAL_OFF_POSITION=1|SYMB=TMFL6|CURR=0|KIND=F"
    "|EXCHANGE=TIMEX|COMMODX=TMFL6|ID=TMFL6|SUB_NO=0|COMMODITY=FITM|COMNAME_V=微台指 202612"
    "|MONTH=202612|CP=F|STRIKE_PRICE=0.00|LAST_PRICE=38683.0000|NET_LOTS_B=1"
    "|OPEN_B_PRICE=38671.0000|OPEN_B=0|ORDER_B=1|MATCH_B=1|MATCH_B_PR"
)


def test_ac6_the_position_reply_seen_on_2026_12_09_is_read_and_kept_once() -> None:
    broker, control, said = make()
    assert broker.position() == 0
    control.position = HELD_LONG  # 不是剛成交：不等，直接回元大的數字
    assert broker.position() == 1
    assert broker.position() == 1
    kept = [line for line in said if "原文" in line]
    assert len(kept) == 1 and HELD_LONG in kept[0]  # 第一次查到部位：整段原文留一次，之後好對格式


def test_ac6_a_position_reply_nobody_can_read_is_position_unknown_not_a_crash() -> None:
    """2026-12-09：讀不懂的回應變成 YuantaFormatError 一路丟到最外面，交易程式結束。"""
    broker, control, said = make()
    control.position = (
        "RETC=00000|EMSG=查詢完成 (1)|TOTAL_OFF_POSITION=1|SYMB=TMFL6|SOMETHING_NEW=1"
    )
    with pytest.raises(PositionUnknown, match="不猜"):
        broker.position()
    assert any("SOMETHING_NEW=1" in line and "原文" in line for line in said)  # 整段原文進紀錄
    control.UserDefinsFunc = lambda params, work_id: 100  # type: ignore[method-assign]  # 不回話
    with pytest.raises(PositionUnknown, match="沒有回來"):
        broker.position()


def test_ac8_the_watchdog_flattens_the_long_it_could_not_read_on_2026_12_09() -> None:
    watch, control, _times = watch_for()
    control.position = HELD_LONG
    watch.flatten("測試")
    assert control.sent[-1][6] == "S"  # 第 7 欄是買賣別：多單要賣出
