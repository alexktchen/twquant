"""A-009 第二段：元大券商（真的送單的那一支）。全部用假的元件，不連元大、不送任何委託。"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Any

import pytest

from autotrade.broker.base import Ack, Broker, Cancelled, Filled, Rejected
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
    control.position = "RETC=00000|EMSG=查詢完成|TOTAL_OFF_POSITION=1"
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


def test_ac6_nothing_creates_it_yet_the_switch_stays_off() -> None:
    import tomllib

    from autotrade.config import ConfigError, parse_config
    from test_a014_runner import CONFIG_PATH

    raw: dict[str, Any] = tomllib.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    with pytest.raises(ConfigError, match=r"還沒寫|還不能|yuanta-verify"):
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


def test_ac7_the_shipped_live_settings_are_refused_until_both_gates_open() -> None:
    import tomllib
    from pathlib import Path

    from autotrade.config import ConfigError, parse_config

    live = Path(__file__).parents[1] / "configs" / "tmf_live.toml"
    raw: dict[str, Any] = tomllib.loads(live.read_text(encoding="utf-8"))
    assert raw["mode"] == "live" and raw["yuanta"]["dry_run"] is False
    with pytest.raises(ConfigError, match="position_stop_loss_twd"):
        parse_config(raw)
    with pytest.raises(ConfigError, match="yuanta-verify"):
        parse_config({**raw, "risk": {**raw["risk"], "position_stop_loss_twd": 3000.0}})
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


def test_ac7_the_agent_will_not_start_with_a_refused_live_file(
    tmp_path: Any, monkeypatch: Any
) -> None:
    from pathlib import Path

    from autotrade import cli
    from autotrade.config import ConfigError
    from test_a014_runner import CONFIG_PATH

    live = Path(__file__).parents[1] / "configs" / "tmf_live.toml"
    quote = tmp_path / "q.exe"
    quote.write_text("x", encoding="utf-8")
    monkeypatch.setattr(
        cli, "run_supervisor", lambda supervisor: (_ for _ in ()).throw(AssertionError("不該開"))
    )
    with pytest.raises(ConfigError, match="position_stop_loss_twd"):
        cli.run_agent(
            CONFIG_PATH, tmp_path, "none", None, "DSN", "TICKS", None, None, None,
            quote_exe=quote, live_config=live,
        )  # fmt: skip
