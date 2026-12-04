"""A-009 第二段（D-233）：元大連線層與驗證指令。全部用假的元件，不連元大、不送任何委託。"""

from __future__ import annotations

import tomllib
from collections import deque
from collections.abc import Callable
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any

import pytest

from autotrade import cli
from autotrade.broker.yuanta import Account, SendFields
from autotrade.broker.yuanta_link import Inbox, YuantaLink, YuantaLinkError, parse_accounts
from autotrade.config import ConfigError, YuantaConfig, YuantaVerifyConfig, parse_config
from autotrade.model import TAIPEI
from autotrade.yuanta_verify import (
    VerifyRefused,
    far_buy_price,
    last_trade,
    parse_query_rows,
    run_verify,
    summary,
    verify_order,
)
from test_a009_yuanta import CFG, SEQ, deal, report
from test_a014_runner import CONFIG_PATH

VCFG = YuantaVerifyConfig(
    host="api.example.test",
    port="443",
    far_pct=0.05,
    min_far_pct=0.03,
    fresh_s=30.0,
    price_tick=1.0,
    logon_timeout_s=30.0,
    wait_s=20.0,
)
NOW = datetime(2026, 12, 4, 9, 30, 0, tzinfo=TAIPEI)
LAST = 41299.0
PRICE = "39234"  # 41299 × 0.95 = 39234.05，往下取整
USER_ID, PASSWORD = "A123456789", "s3cret-pw"
ACC_LIST = "1-980-1112223- -王小明;2-F00-9808900- -王小明"
ME = Account("F00", "9808900", "")
WORKING_ROW = f"Omkt=F|Mktt=0|Symb=TMFL6|Buys=B|O_Prc={PRICE}|O_Qty=1|Order_No=A0001|D_Flag=1"


class FakeControl:
    """假的元大元件：照劇本回話，事件要等有人跑訊息迴圈才送達（跟真的一樣）。"""

    def __init__(self, inbox: Inbox) -> None:
        self.inbox = inbox
        self.pending: deque[Callable[[], None]] = deque()
        self.calls: list[tuple[Any, ...]] = []
        self.sent: list[tuple[str, ...]] = []
        self.logon_status = 2
        self.casq = "CERT01"
        self.send_results = deque([f"{SEQ}|0000|", "2026120400000013A0EO|0000|"])
        self.on_new: list[list[str]] = [report(Ts_Code="04", O_Prc=PRICE)]
        self.on_cancel: list[list[str]] = [
            report(Ts_Code="07", O_Prc=PRICE, Kill_Qty="1", Work_Qty="0", Oseq_No="other")
        ]
        self.working: deque[tuple[int, str]] = deque()  # 每查一次「還掛著的」用掉一個；用完回 0 筆
        self.logged_out = False

    def SetLog(self, enable: int) -> None:
        self.calls.append(("SetLog", enable))

    def SetFutOrdConnection(self, user_id: str, password: str, host: str, port: str) -> int:
        self.calls.append(("logon", user_id, password, host, port))
        self.pending.append(lambda: self.inbox.OnLogonS(None, 201, "", "", ""))
        self.pending.append(
            lambda: self.inbox.OnLogonS(None, self.logon_status, ACC_LIST, self.casq, "0")
        )
        return 3

    def SendOrderF(self, *fields: str) -> str:
        self.sent.append(fields)
        for values in self.on_new if fields[0] == "01" else self.on_cancel:
            self.pending.append(partial(self.inbox.OnOrdRptF, None, *values))
        return self.send_results.popleft()

    def ReportQuery(
        self, func: str, bhno: str, acno: str, suba: str, stus: str, kind: str, cflg: str
    ) -> int:
        self.calls.append(("orders", func, bhno, acno, suba, stus, kind, cflg))
        answer = (0, "")
        if (stus, cflg) == ("1", "0") and self.working:
            answer = self.working.popleft()
        self.pending.append(lambda: self.inbox.OnReportQuery(None, *answer))
        return 100

    def UserDefinsFunc(self, params: str, work_id: str) -> int:
        self.calls.append(("query", params, work_id))
        self.pending.append(lambda: self.inbox.OnUserDefinsFuncResult(None, 0, "", work_id))
        return 100

    def DoLogout(self) -> None:
        self.logged_out = True


class Bench:
    """假的元件＋連線＋一次驗證要的東西。"""

    def __init__(self) -> None:
        self.inbox = Inbox()
        self.control = FakeControl(self.inbox)
        self.link = YuantaLink(self.control, self.inbox, self.pump)
        self.said: list[str] = []
        self.asked: list[str] = []
        self.answer = PRICE
        self.prices = deque([(NOW - timedelta(seconds=2), LAST)])
        self.now = NOW

    def pump(self, done: Callable[[], bool], timeout_s: float) -> bool:
        while not done():
            if not self.control.pending:
                return False
            self.control.pending.popleft()()
        return True

    def reference(self) -> tuple[datetime, float]:
        return self.prices.popleft() if len(self.prices) > 1 else self.prices[0]

    def confirm(self, question: str) -> str:
        self.asked.append(question)
        return self.answer

    def run(self, ycfg: YuantaConfig = CFG) -> Any:
        return run_verify(
            self.link,
            ycfg,
            VCFG,
            (USER_ID, PASSWORD),
            self.reference,
            self.confirm,
            self.said.append,
            lambda: self.now,
        )

    @property
    def text(self) -> str:
        return "\n".join(self.said)


# ---- AC6 連線層


def test_ac6_logon_keeps_only_futures_accounts_and_turns_the_packet_log_off() -> None:
    bench = Bench()
    logon = bench.link.logon(USER_ID, PASSWORD, "h", "443", 30.0)
    assert bench.control.calls[0] == ("SetLog", 0)  # 一建立就關：封包記錄檔可能含身分證字號
    assert logon.accounts == (ME,) and logon.has_cert and logon.status == 2
    assert parse_accounts("2-F00-9808900-0001-某人;") == (Account("F00", "9808900", "0001"),)


@pytest.mark.parametrize(("status", "why"), [(5, "密碼錯誤"), (-102, "無 API 權限")])
def test_ac6_a_refused_logon_raises_without_leaking_the_credentials(status: int, why: str) -> None:
    bench = Bench()
    bench.control.logon_status = status
    with pytest.raises(YuantaLinkError, match=why) as caught:
        bench.link.logon(USER_ID, PASSWORD, "h", "443", 30.0)
    assert USER_ID not in str(caught.value) and PASSWORD not in str(caught.value)


def test_ac6_no_logon_answer_in_time_raises_and_names_the_host() -> None:
    bench = Bench()
    bench.control.SetFutOrdConnection = lambda *args: 3  # type: ignore[method-assign]
    with pytest.raises(YuantaLinkError, match=r"沒有等到登入結果.*h:443"):
        bench.link.logon(USER_ID, PASSWORD, "h", "443", 30.0)


def test_ac6_send_hands_over_the_fifteen_fields_and_parses_the_answer() -> None:
    bench = Bench()
    fields = verify_order(NOW, LAST, CFG, VCFG, ME)
    result = bench.link.send(fields)
    assert bench.control.sent == [fields.args()] and len(fields.args()) == 15
    assert (result.seq, result.ok) == (SEQ, True)


# ---- AC7 驗證用的那一筆委託


def test_ac7_the_order_is_one_lot_buy_limit_rod_far_below_the_last_trade() -> None:
    fields = verify_order(NOW, LAST, CFG, VCFG, ME)
    assert fields.args() == (
        "01", "0", "F00", "9808900", "", "", "B", "TMFL6", PRICE, "1", "", "L", "R", "", "",
    )  # fmt: skip
    assert far_buy_price(41300.0, VCFG) == 39235.0
    # 設定檔的限價條件就算是 IOC，驗證也一定用當日有效（要掛著才驗得到刪單）
    ioc = YuantaConfig("TMF", "", "P", "I", "I", True)
    assert verify_order(NOW, LAST, ioc, VCFG, ME).order_cond == "R"


def test_ac7_a_stale_or_missing_reference_price_refuses(tmp_path: Path) -> None:
    bench = Bench()
    bench.prices = deque([(NOW - timedelta(seconds=31), LAST)])
    with pytest.raises(VerifyRefused, match="超過 30 秒"):
        bench.run()
    assert bench.control.calls == [("SetLog", 0)]  # 還沒登入就停了
    ticks = tmp_path / "ticks.csv"
    with pytest.raises(VerifyRefused, match="找不到今天的行情檔"):
        last_trade(ticks)
    ticks.write_text("t,price,size,bid,ask\n", encoding="utf-8")
    with pytest.raises(VerifyRefused, match="還沒有任何一筆"):
        last_trade(ticks)
    ticks.write_text(
        "t,price,size,bid,ask\n2026-12-04T09:29:57+08:00,41290,1,41289,41290\n"
        "2026-12-04T09:29:58.048000+08:00,41299,2,41298,41299\n",
        encoding="utf-8",
    )
    assert last_trade(ticks) == (datetime(2026, 12, 4, 9, 29, 58, 48000, tzinfo=TAIPEI), LAST)


# ---- AC8 正常走完：送出 → 委託回報 → 刪單 → 刪單回報 → 確認沒有掛著的單


def test_ac8_accepted_then_cancelled_leaves_nothing_resting() -> None:
    bench = Bench()
    verdict = bench.run()
    new, gone = bench.control.sent
    assert new[0] == "01" and (new[6], new[8], new[9], new[11], new[12]) == (
        "B",
        PRICE,
        "1",
        "L",
        "R",
    )
    assert (gone[0], gone[5], gone[9]) == ("03", "A0001", "")  # 刪單：帶委託書號、不帶口數
    assert verdict.sent and verdict.accepted and verdict.cancelled
    assert not (verdict.may_rest or verdict.filled or verdict.rejected)
    assert bench.control.logged_out
    assert f"請輸入委託價 {PRICE}" in bench.asked[0]
    assert "買進 TMFL6 1 口，限價 39234 點、當日有效" in bench.text
    assert "回報裡的原委託流水號跟送單拿到的：一樣" in verdict.answers
    assert "元大給的委託書號：A0001" in verdict.answers
    assert "委託已經刪掉" in summary(verdict)[-1]
    # 送之前先數過一次掛著的單，最後再查一次
    working = [
        call for call in bench.control.calls if call[0] == "orders" and call[5:] == ("1", "*", "0")
    ]
    assert len(working) == 2


def test_ac8_nothing_printed_shows_the_id_password_or_full_account() -> None:
    bench = Bench()
    bench.run()
    assert USER_ID not in bench.text and PASSWORD not in bench.text
    assert "9808900" not in bench.text and "****900" in bench.text


def test_ac8_a_report_whose_serial_differs_is_recognised_by_its_content() -> None:
    bench = Bench()
    bench.control.on_new = [report(Ts_Code="04", O_Prc=PRICE, Oseq_No="something-else")]
    verdict = bench.run()
    assert verdict.accepted and verdict.cancelled and not verdict.may_rest
    assert "回報裡的原委託流水號跟送單拿到的：不一樣（這次是用內容認的）" in verdict.answers


# ---- AC9 沒有確認就不送


@pytest.mark.parametrize("answer", ["", "y", "39235", "yes"])
def test_ac9_anything_but_the_exact_price_sends_nothing(answer: str) -> None:
    bench = Bench()
    bench.answer = answer
    verdict = bench.run()
    assert bench.control.sent == [] and not verdict.sent
    assert bench.control.logged_out
    assert summary(verdict) == ["結果：沒有送出委託。"]


def test_ac9_a_price_that_moved_close_before_sending_refuses() -> None:
    bench = Bench()
    # 確認之後再看一次行情：跌到離委託價不到 3%
    bench.prices = deque(
        [(NOW - timedelta(seconds=2), LAST), (NOW - timedelta(seconds=1), 40000.0)]
    )
    with pytest.raises(VerifyRefused, match="不到 3%"):
        bench.run()
    assert bench.control.sent == [] and bench.control.logged_out


def test_ac9_no_send_when_resting_orders_cannot_be_counted_first() -> None:
    bench = Bench()
    original = bench.control.ReportQuery

    def broken(func: str, bhno: str, acno: str, suba: str, stus: str, kind: str, cflg: str) -> int:
        return (
            -3 if (stus, cflg) == ("1", "0") else original(func, bhno, acno, suba, stus, kind, cflg)
        )

    bench.control.ReportQuery = broken  # type: ignore[method-assign]
    with pytest.raises(YuantaLinkError, match="委託查詢送不出去"):
        bench.run()
    assert bench.control.sent == [] and bench.asked == [] and bench.control.logged_out


# ---- AC10 被拒絕：不刪單，也沒有東西留在帳上


def test_ac10_a_rejected_order_is_not_cancelled() -> None:
    bench = Bench()
    bench.control.on_new = [
        report(Ts_Code="05", O_Prc=PRICE, Order_No="", Err_Code="1234", Err_Msg="商品代碼錯誤")
    ]
    verdict = bench.run()
    assert len(bench.control.sent) == 1
    assert verdict.rejected and not (verdict.accepted or verdict.cancelled or verdict.may_rest)
    assert "商品代碼 TMFL6：被拒絕" in verdict.answers
    assert "商品代碼錯誤" in bench.text
    assert "被拒絕，沒有進到交易所" in summary(verdict)[-1]


# ---- AC11 沒辦法確定清乾淨時要明講


def test_ac11_no_report_falls_back_to_the_query_then_cancels() -> None:
    bench = Bench()
    bench.control.on_new = []
    bench.control.working = deque([(0, ""), (1, WORKING_ROW)])  # 送之前 0 筆；之後查到我們那一筆
    verdict = bench.run()
    assert bench.control.sent[1][0] == "03" and bench.control.sent[1][5] == "A0001"
    assert verdict.cancelled and not verdict.may_rest


def test_ac11_a_cancel_without_confirmation_says_the_order_may_still_rest() -> None:
    bench = Bench()
    bench.control.on_cancel = []
    bench.control.working = deque([(0, ""), (1, WORKING_ROW)])  # 最後一查還在
    verdict = bench.run()
    assert verdict.sent and verdict.accepted and not verdict.cancelled and verdict.may_rest
    assert "可能還掛著" in summary(verdict)[-1]


def test_ac11_an_unreadable_answer_to_the_send_still_counts_as_sent() -> None:
    bench = Bench()
    bench.control.send_results = deque(["garbage"])
    bench.control.on_new = []
    bench.control.working = deque([(0, ""), (1, "格式跟文件不一樣的東西")])
    verdict = bench.run()
    assert verdict.sent and verdict.may_rest  # 掛著的單從 0 變 1：不靠我們讀不讀得懂格式
    assert "garbage" in bench.text


def test_ac11_a_fill_is_shouted() -> None:
    bench = Bench()
    filled = deal(O_Prc=PRICE, A_Prc=PRICE)
    original = bench.control.SendOrderF

    def send(*fields: str) -> str:
        answer = original(*fields)
        if fields[0] == "01":
            bench.control.pending.appendleft(lambda: bench.inbox.OnOrdMatF(None, *filled))
        return answer

    bench.control.SendOrderF = send  # type: ignore[method-assign]
    verdict = bench.run()
    assert verdict.filled
    assert any("成交了" in line for line in summary(verdict))


def test_ac11_query_rows_split_on_each_omkt() -> None:
    rows = parse_query_rows("Omkt=F|Symb=TMFL6| Order_No = A0001 |Omkt=O|Symb=TXO|Order_No=B0002")
    assert rows == [
        {"Omkt": "F", "Symb": "TMFL6", "Order_No": "A0001"},
        {"Omkt": "O", "Symb": "TXO", "Order_No": "B0002"},
    ]
    assert parse_query_rows("") == []


# ---- AC12 指令：不是真人在鍵盤前、或在程式庫裡，就不跑


def _no_link() -> Any:
    raise AssertionError("不該建立元件")


def test_ac12_without_a_keyboard_nothing_is_opened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "open_link", _no_link)
    code = cli.main(["yuanta-verify", "--config", str(CONFIG_PATH), "--agent-dir", str(tmp_path)])
    assert code == 2 and "不是鍵盤" in capsys.readouterr().out  # pytest 底下的輸入不是鍵盤


def test_ac12_inside_a_repository_it_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / ".git").mkdir()
    inner = tmp_path / "a" / "b"
    inner.mkdir(parents=True)
    monkeypatch.chdir(inner)
    monkeypatch.setattr(cli, "open_link", _no_link)
    assert cli.main(["yuanta-verify", "--component-only"]) == 2
    assert "程式庫以外" in capsys.readouterr().out


def test_ac12_missing_credentials_or_sections_stop_before_the_component(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "open_link", _no_link)
    for name in ("YUANTA_ID", "YUANTA_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(ConfigError, match="YUANTA_ID、YUANTA_PASSWORD"):
        cli.run_yuanta_verify(CONFIG_PATH, None, tmp_path, None, None, False, keyboard=lambda: True)
    raw = tomllib.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    bare = tmp_path / "bare.toml"
    text = CONFIG_PATH.read_text(encoding="utf-8")
    bare.write_text(
        text[: text.index("[yuanta_verify]")] + text[text.index("[watchdog]") :], "utf-8"
    )
    assert "yuanta_verify" in raw
    assert cli.main(["yuanta-verify", "--config", str(bare), "--agent-dir", str(tmp_path)]) == 2
    assert "[yuanta_verify]" in capsys.readouterr().out


# ---- AC13 設定檔


def test_ac13_the_shipped_settings_and_bad_values() -> None:
    raw = tomllib.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    cfg = parse_config(raw).yuanta_verify
    assert cfg is not None and cfg.host == "api.yuantafutures.com.tw" and cfg.port == "443"
    assert 0 < cfg.min_far_pct <= cfg.far_pct < 0.10

    def with_verify(**changes: object) -> dict[str, Any]:
        return {**raw, "yuanta_verify": {**raw["yuanta_verify"], **changes}}

    for changes, why in (
        ({"far_pct": 0.10}, "漲跌幅"),  # 再遠會被交易所退回
        ({"min_far_pct": 0.06}, "min_far_pct"),
        ({"min_far_pct": 0.0}, "min_far_pct"),
        ({"port": "https"}, "port"),
        ({"fresh_s": 0}, "大於 0"),
        ({"price_tick": 0}, "大於 0"),
    ):
        with pytest.raises(ConfigError, match=why):
            parse_config(with_verify(**changes))
    missing = {k: v for k, v in raw["yuanta_verify"].items() if k != "wait_s"}
    with pytest.raises(ConfigError, match="wait_s"):
        parse_config({**raw, "yuanta_verify": missing})
    assert (
        parse_config({k: v for k, v in raw.items() if k != "yuanta_verify"}).yuanta_verify is None
    )
    # 模擬設定檔不能真的送出（D-238）
    with pytest.raises(ConfigError, match="只能用在真單"):
        parse_config({**raw, "yuanta": {**raw["yuanta"], "dry_run": False}})


def test_ac13_send_fields_type_is_what_the_link_takes() -> None:
    assert isinstance(verify_order(NOW, LAST, CFG, VCFG, ME), SendFields)


def test_ac12_input_that_has_ended_counts_as_not_confirmed() -> None:
    def ended(question: str) -> str:
        raise EOFError

    assert cli.typed_or_nothing(ended)("確定？") == ""
    assert cli.typed_or_nothing(lambda question: "39234")("確定？") == "39234"
