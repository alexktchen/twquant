"""A-008：元大國內行情。全部用假的元件，不連元大。欄位樣本是 2026-12-03 夜盤實際收到的。"""

from __future__ import annotations

import tomllib
from collections.abc import Callable
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Any

import pytest

from autotrade import cli
from autotrade.broker.yuanta_link import YuantaLinkError
from autotrade.config import ConfigError, parse_config
from autotrade.feed.recorded import read_recorded_day
from autotrade.feed.yuanta_quote import (
    HEADER_LINE,
    QuoteFormatError,
    TickMaker,
    match_time,
    parse_mkt_all,
    row_line,
)
from autotrade.feed.yuanta_quote_link import QuoteFeed, QuoteInbox, Session, run, session_at
from autotrade.model import TAIPEI
from test_a014_runner import CONFIG_PATH

AT = datetime(2026, 12, 3, 23, 57, 42, tzinfo=TAIPEI)
# 2026-12-03 23:57:42 實際收到的一筆 OnGetMktAll（不含最後的盤別）
SAMPLE = (
    "TMFL6", "42022", "42000", "42112", "41034", "46224", "37820", "235731262000", "42064", "2",
    "329950", "1,1,5,3,12", "42063,42062,42060,42059,42058", "2,4,4,6,4",
    "42064,42066,42067,42068,42069", "42059", "2", "0", "",
)  # fmt: skip


def quote(total: int, price: str = "42064", stamp: str = "235731262000") -> tuple[str, ...]:
    values = list(SAMPLE)
    values[7], values[8], values[10] = stamp, price, str(total)
    return tuple(values)


def cfg() -> Any:
    loaded = parse_config(tomllib.loads(CONFIG_PATH.read_text(encoding="utf-8"))).yuanta_quote
    assert loaded is not None
    return loaded


# ---- AC1 拆欄位


def test_ac1_a_real_quote_becomes_price_volume_and_best_bid_ask() -> None:
    q = parse_mkt_all(SAMPLE, AT)
    assert (q.symbol, q.price, q.qty, q.total) == ("TMFL6", 42064.0, 2, 329950)
    assert (q.bid, q.ask) == (42063.0, 42064.0)
    assert q.ts == datetime(2026, 12, 3, 23, 57, 31, 262000, tzinfo=TAIPEI)


@pytest.mark.parametrize(
    ("values", "why"),
    [
        (SAMPLE[:-1], "19 個欄位"),
        (quote(1, stamp="1000 0420020"), "12 位數字"),
        (quote(1, stamp="256000000000"), "讀不懂"),
        (quote(1, price="abc"), "成交價不是數字"),
    ],
)
def test_ac1_a_malformed_quote_raises(values: tuple[str, ...], why: str) -> None:
    with pytest.raises(QuoteFormatError, match=why):
        parse_mkt_all(values, AT)


def test_ac1_a_trade_from_just_before_midnight_keeps_its_own_date() -> None:
    after_midnight = datetime(2026, 12, 4, 0, 0, 1, tzinfo=TAIPEI)
    assert match_time("235959500000", after_midnight).date().isoformat() == "2026-12-03"
    assert match_time("000000900000", after_midnight).date().isoformat() == "2026-12-04"
    with pytest.raises(ValueError, match="時區"):
        match_time("235959500000", after_midnight.replace(tzinfo=None))


def test_ac1_no_bid_or_ask_is_none() -> None:
    values = list(SAMPLE)
    values[12], values[14] = "0,0,0,0,0", ""
    q = parse_mkt_all(tuple(values), AT)
    assert (q.bid, q.ask) == (None, None)


# ---- AC2 總量變大＝新的成交


def test_ac2_ticks_come_from_the_growing_total() -> None:
    maker = TickMaker("TMFL6")
    assert maker.feed(parse_mkt_all(quote(329950), AT)) is None  # 第一次只記住總量
    assert maker.feed(parse_mkt_all(quote(329950), AT)) is None  # 只有五檔變了
    row = maker.feed(parse_mkt_all(quote(329953, "42063", "235731907000"), AT))
    assert row is not None and row[1:] == (42063.0, 3, 42063.0, 42064.0)
    assert row_line(row) == "2026-12-03T23:57:31.907000+08:00,42063,3,42063,42064\n"
    assert maker.feed(parse_mkt_all(quote(12), AT)) is None  # 換盤從頭算
    assert maker.feed(parse_mkt_all(quote(13), AT)) is not None
    other = list(quote(99))
    other[0] = "TXFL6"
    assert maker.feed(parse_mkt_all(tuple(other), AT)) is None


def test_ac2_a_trade_without_a_price_raises() -> None:
    maker = TickMaker("TMFL6")
    maker.feed(parse_mkt_all(quote(1), AT))
    with pytest.raises(QuoteFormatError, match="成交價是 0"):
        maker.feed(parse_mkt_all(quote(2, price="0"), AT))


# ---- AC3 哪一盤


def test_ac3_session_follows_the_clock_and_the_night_crosses_midnight() -> None:
    c = cfg()

    def at(h: int, m: int, day: int = 4) -> Session | None:
        return session_at(datetime(2026, 12, day, h, m, tzinfo=TAIPEI), c)

    day = at(9, 0)
    assert day is not None and (day.name, day.port, day.req_type) == ("日盤", "443", 1)
    assert day.ends == datetime(2026, 12, 4, 13, 45, 30, tzinfo=TAIPEI)
    evening = at(20, 0)
    assert evening is not None and (evening.port, evening.req_type) == ("442", 2)
    assert evening.ends == datetime(2026, 12, 5, 5, 0, 30, tzinfo=TAIPEI)
    late = at(1, 0)
    assert late is not None and late.ends == datetime(2026, 12, 4, 5, 0, 30, tzinfo=TAIPEI)
    assert at(7, 0) is None and at(14, 0) is None


def test_ac3_no_session_over_the_weekend_except_the_tail_of_friday_night() -> None:
    c = cfg()

    def at(day: int, h: int) -> Session | None:
        return session_at(datetime(2026, 12, day, h, 0, tzinfo=TAIPEI), c)

    tail = at(5, 1)  # 週六凌晨：週五夜盤還在
    assert tail is not None and tail.name == "夜盤"
    assert at(5, 9) is None and at(5, 20) is None  # 週六白天、晚上
    assert at(6, 1) is None and at(6, 9) is None and at(6, 20) is None  # 週日
    assert at(7, 1) is None  # 週一凌晨：週日沒有夜盤
    assert at(7, 9) is not None


def test_ac6_over_the_weekend_it_waits_for_monday_morning() -> None:
    from autotrade.feed.yuanta_quote_link import next_session_start

    c = cfg()
    monday = datetime(2026, 12, 7, 8, 44, tzinfo=TAIPEI)
    for day, h in ((5, 6), (5, 9), (5, 14), (5, 20), (6, 9), (6, 20), (7, 1)):
        assert next_session_start(datetime(2026, 12, day, h, 0, tzinfo=TAIPEI), c) == monday


# ---- AC4 登入、訂閱、寫檔、出事就結束


class FakeQuoteCtrl:
    def __init__(self, inbox: QuoteInbox) -> None:
        self.inbox = inbox
        self.calls: list[tuple[Any, ...]] = []
        self.logon_status = 2
        self.reg_ret = 0
        self.pending: list[Callable[[], None]] = []

    def SetMktLogon(self, *args: Any) -> None:
        self.calls.append(("logon", *args))
        self.pending.append(lambda: self.inbox.OnMktStatusChange(None, 1, "連線成功", 2))
        self.pending.append(lambda: self.inbox.OnMktStatusChange(None, self.logon_status, "x", 2))

    def AddMktReg(self, *args: Any) -> int:
        self.calls.append(("reg", *args))
        return self.reg_ret


class Bench:
    def __init__(self, tmp: Path) -> None:
        self.now = AT
        self.inbox = QuoteInbox(clock=lambda: self.now)
        self.ctrl = FakeQuoteCtrl(self.inbox)
        self.script: list[Callable[[], None]] = []
        self.feed = QuoteFeed(self.ctrl, self.inbox, self.pump, tmp / "ticks.csv", lambda _t: None)

    def pump(self, done: Callable[[], bool], timeout_s: float) -> bool:
        while not done() and self.ctrl.pending:
            self.ctrl.pending.pop(0)()
        if not done() and self.script:
            self.script.pop(0)()
        self.now += timedelta(seconds=timeout_s if not done() else 0.1)
        return done()

    def push(self, total: int, price: str = "42064") -> Callable[[], None]:
        return lambda: self.inbox.OnGetMktAll(None, *quote(total, price), 2)


NIGHT = Session("夜盤", "442", 2, AT + timedelta(hours=5))


def test_ac4_logon_and_subscribe_use_the_real_parameters(tmp_path: Path) -> None:
    b = Bench(tmp_path)
    b.feed.logon("A123456789", "pw", "host", NIGHT, 20.0)
    b.feed.subscribe("TMFL6", NIGHT)
    assert b.ctrl.calls == [
        ("logon", "A123456789", "pw", "host", "442", 2, 0),
        ("reg", "TMFL6", "4", 2, 0),
    ]
    b.ctrl.reg_ret = 1
    with pytest.raises(YuantaLinkError, match="代碼長度"):
        b.feed.subscribe("TM", NIGHT)


def test_ac4_a_refused_or_silent_logon_raises_without_the_password(tmp_path: Path) -> None:
    b = Bench(tmp_path)
    b.ctrl.logon_status = -2
    with pytest.raises(YuantaLinkError, match="行情登入失敗") as caught:
        b.feed.logon("A123456789", "secret-pw", "host", NIGHT, 20.0)
    assert "secret-pw" not in str(caught.value) and "A123456789" not in str(caught.value)
    silent = Bench(tmp_path)
    silent.ctrl.SetMktLogon = lambda *args: None  # type: ignore[method-assign]
    with pytest.raises(YuantaLinkError, match="沒有登入行情主機"):
        silent.feed.logon("A123456789", "pw", "host", NIGHT, 20.0)


def test_ac4_quotes_become_lines_in_the_same_format_the_trader_reads(tmp_path: Path) -> None:
    b = Bench(tmp_path)
    b.script = [b.push(100), b.push(101, "42065"), b.push(101), b.push(104, "42063")]
    run(
        b.feed,
        TickMaker("TMFL6"),
        NIGHT,
        60.0,
        1.0,
        lambda: b.now,
        stop_at=AT + timedelta(seconds=10),
    )
    text = (tmp_path / "ticks.csv").read_text(encoding="utf-8")
    assert text.startswith(HEADER_LINE) and b.feed.written == 2
    ticks = read_recorded_day(
        tmp_path / "ticks.csv", AT.date(), time(0, 0), time(23, 59, 59)
    )  # 交易程式讀行情檔的同一支
    assert [(t.price, t.qty, t.bid, t.ask) for t in ticks] == [
        (42065.0, 1, 42063.0, 42064.0),
        (42063.0, 3, 42063.0, 42064.0),
    ]
    # 重開：接著寫，不重寫欄位名稱
    again = Bench(tmp_path)
    again.script = [again.push(200), again.push(201)]
    run(
        again.feed,
        TickMaker("TMFL6"),
        NIGHT,
        60.0,
        1.0,
        lambda: again.now,
        stop_at=AT + timedelta(seconds=5),
    )
    assert (tmp_path / "ticks.csv").read_text(encoding="utf-8").count("t,price") == 1
    assert (
        len(read_recorded_day(tmp_path / "ticks.csv", AT.date(), time(0, 0), time(23, 59, 59))) == 3
    )


def test_ac4_a_broken_link_or_silence_raises_so_the_agent_restarts(tmp_path: Path) -> None:
    b = Bench(tmp_path)
    b.script = [b.push(1), lambda: b.inbox.OnMktStatusChange(None, -1, "網路連線中斷", 2)]
    with pytest.raises(YuantaLinkError, match="連線斷了"):
        run(b.feed, TickMaker("TMFL6"), NIGHT, 60.0, 1.0, lambda: b.now)
    quiet = Bench(tmp_path / "q")
    (tmp_path / "q").mkdir()
    with pytest.raises(YuantaLinkError, match="秒沒有收到任何報價"):
        run(quiet.feed, TickMaker("TMFL6"), NIGHT, 5.0, 1.0, lambda: quiet.now)


def test_ac4_a_half_written_file_is_refused(tmp_path: Path) -> None:
    (tmp_path / "ticks.csv").write_text(HEADER_LINE + "2026-12-03T23:57:31", encoding="utf-8")
    b = Bench(tmp_path)
    with pytest.raises(ValueError, match="沒有寫完"):
        b.feed.prepare()


# ---- AC5 設定檔與指令


def test_ac4_a_refused_logon_waits_before_the_program_ends() -> None:
    """2026-12-05：被拒絕還每分鐘重登，一天撞了 245 次。"""
    from autotrade.feed.yuanta_quote_link import wait_after_refusal

    clock = [datetime(2026, 12, 7, 8, 44, tzinfo=TAIPEI)]
    slept: list[float] = []
    said: list[str] = []

    def sleep(seconds: float) -> None:
        slept.append(seconds)
        clock[0] += timedelta(seconds=seconds)

    wait_after_refusal("行情登入失敗：-2 超過登入上限", 900.0, lambda: clock[0], sleep, said.append)
    assert sum(slept) == 900.0 and max(slept) <= 30.0
    assert "超過登入上限" in said[0] and "08:59:00" in said[0]
    slept.clear()
    wait_after_refusal("x", 0.0, lambda: clock[0], sleep, said.append)  # 0＝不等
    assert slept == [] and len(said) == 1
    assert cfg().logon_retry_wait_s == 900.0


def test_ac5_the_shipped_settings_and_bad_values() -> None:
    raw = tomllib.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    c = cfg()
    assert (c.host, c.day_port, c.night_port) == ("apiquote.yuantafutures.com.tw", "443", "442")
    assert c.day_start == time(8, 44)

    def with_quote(**changes: object) -> dict[str, Any]:
        return {**raw, "yuanta_quote": {**raw["yuanta_quote"], **changes}}

    for changes, why in (
        ({"day_port": "x"}, "埠要是數字"),
        ({"stale_s": 0}, "大於 0"),
        ({"logon_retry_wait_s": -1}, "不能是負的"),
        ({"night_end": "09:00:00"}, "night_end < day_start"),
    ):
        with pytest.raises(ConfigError, match=why):
            parse_config(with_quote(**changes))
    assert parse_config({k: v for k, v in raw.items() if k != "yuanta_quote"}).yuanta_quote is None


def test_ac5_the_command_refuses_inside_a_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / ".git").mkdir()
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ConfigError, match="程式庫以外"):
        cli.run_yuanta_ticks(CONFIG_PATH, tmp_path / "ticks.csv", None, 1.0)


# ---- AC6 接進 agent


def test_ac6_between_sessions_it_waits_for_the_next_one() -> None:
    from autotrade.feed.yuanta_quote_link import next_session_start

    c = cfg()
    assert next_session_start(datetime(2026, 12, 4, 7, 0, tzinfo=TAIPEI), c) == datetime(
        2026, 12, 4, 8, 44, tzinfo=TAIPEI
    )
    assert next_session_start(datetime(2026, 12, 4, 14, 0, tzinfo=TAIPEI), c) == datetime(
        2026, 12, 4, 14, 59, tzinfo=TAIPEI
    )


def test_ac6_the_agent_runs_the_32_bit_program_into_its_own_tick_file(tmp_path: Path) -> None:
    from datetime import date

    from autotrade.agent import YUANTA_TICKS_NAME, AgentSetup, day_plan

    loaded = parse_config(tomllib.loads(CONFIG_PATH.read_text(encoding="utf-8")))
    assert loaded.agent is not None
    exe = tmp_path / "quote" / "twquant-quote.exe"
    setup = AgentSetup("py", CONFIG_PATH, tmp_path, "none", "sim", "DSN", "TICKS", quote_exe=exe)
    plan = day_plan(setup, loaded.agent, time(13, 45), date(2026, 12, 4))
    quote_child = next(child for child in plan.children if child.name == "quote")
    assert quote_child.args[:2] == (str(exe), "yuanta-ticks")
    assert quote_child.args[quote_child.args.index("--out") + 1] == str(
        plan.folder / YUANTA_TICKS_NAME
    )
    # 交易程式與看門程式改看元大的逐筆（使用者 2026-12-04：「交易程式改看元大行情」）；富邦的照錄
    for name in ("run", "watchdog"):
        child = next(c for c in plan.children if c.name == name)
        assert child.args[child.args.index("--ticks-file") + 1] == str(
            plan.folder / YUANTA_TICKS_NAME
        )
    fubon = next(c for c in plan.children if c.name == "ticks")
    assert fubon.args[fubon.args.index("--out") + 1] == str(plan.folder / "ticks.csv")
    python = tmp_path / "python.exe"
    dev = day_plan(
        AgentSetup("py", CONFIG_PATH, tmp_path, "none", "sim", "DSN", "TICKS", quote_exe=python),
        loaded.agent,
        time(13, 45),
        date(2026, 12, 4),
    )
    dev_child = next(child for child in dev.children if child.name == "quote")
    assert dev_child.args[:4] == (str(python), "-m", "autotrade", "yuanta-ticks")
    plain = day_plan(
        AgentSetup("py", CONFIG_PATH, tmp_path, "none", "sim", "DSN", "TICKS"),
        loaded.agent,
        time(13, 45),
        date(2026, 12, 4),
    )
    assert "quote" not in [child.name for child in plain.children]
    run_child = next(c for c in plain.children if c.name == "run")
    assert run_child.args[run_child.args.index("--ticks-file") + 1] == str(
        plain.folder / "ticks.csv"
    )


def test_ac6_launch_file_takes_a_relative_quote_program(tmp_path: Path) -> None:
    launch = tmp_path / "launch.toml"
    launch.write_text(
        'config = "configs/tmf_sim.toml"\ndir = "data"\nstrategy = "none"\ndsn_env = "X"\n'
        'quote_exe = "quote/twquant-quote.exe"\n',
        encoding="utf-8",
    )
    args = cli.read_launch(launch)
    assert args["quote_exe"] == (tmp_path / "quote" / "twquant-quote.exe").resolve()
