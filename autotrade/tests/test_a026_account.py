"""A-026：元大帳戶的餘額。全部用假的元件與假的資料庫，不連元大、不送任何委託。"""

from __future__ import annotations

import json
import tomllib
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any

import pytest

from autotrade import cli
from autotrade.account import (
    ACCOUNT_DDL,
    ACCOUNT_NAME,
    account_row,
    parse_equity,
    parse_open_lots,
    snapshot,
)
from autotrade.account_loop import AccountWatch
from autotrade.agent import AgentSetup, day_plan
from autotrade.broker.yuanta import YuantaFormatError
from autotrade.config import AccountConfig, ConfigError, parse_config
from autotrade.model import TAIPEI
from autotrade.relay import Relay
from test_a009_yuanta_verify import PASSWORD, USER_ID, Bench, FakeControl
from test_a014_runner import CONFIG_PATH

NOW = datetime(2026, 12, 3, 22, 29, 4, tzinfo=TAIPEI)
CFG = AccountConfig("api.example.test", "443", 300.0, 30.0, 20.0)
# 2026-12-03 實測回來的樣子（數字換掉、欄位照抄）
EQUITY_TEXT = (
    "RETC=00000|TIME=222904|EMSG=查詢完成|EQUITY=123,456.00|ALL_FULL_IM=0.00|CANUSE_MARGIN=88456.00|"
    "RISK_RATE=0.00|DAYTRADE_RISK=0.00|ALL_RISK_RATE=352.80|CASH_FORWARD=0.00|ACCOUNTING=0.00|"
    "COMMISSION_ALL=30.00|TAX_RATE=17.00|GRANTAL=-120.00|PREMIUM=0.00|BALANCE=123000.00|BOND_AMT=0.00|"
    "COVERED_IM=0.00|OPEN_GL_YES=0.00|FLOAT_MARGIN=456.00|EQUITY2=0.00|ALL_IM=35050.00|ALL_MM=26900.00|"
    "CANUSE_MARGIN2=0.00|CANDRAW_MARGIN=88000.00|NOBOND_AMT=0.00|REDUCE_IM=0.00|UPDATE_TIME=222900|"
    "FLOAT_PREMIUM=0.00|TOTAL_VALUE=0.00|CALL_MARGIN=0.00|ORDER_IM=0.00|ORDER_PREMIUM=0.00"
)
EMPTY_POSITION = "RETC=00000|TIME=222904|EMSG=查無資料 (0)|TOTAL_OFF_POSITION=0"


# ---- AC1 拆元大回來的字串


def test_ac1_equity_fields_become_numbers_in_twd() -> None:
    got = parse_equity(EQUITY_TEXT)
    assert got["equity"] == 123456.0 and got["available"] == 88456.0
    assert (got["initial_margin"], got["maintenance_margin"]) == (35050.0, 26900.0)
    assert (got["open_pnl"], got["closed_pnl"], got["risk_rate"]) == (456.0, -120.0, 352.8)


@pytest.mark.parametrize(
    ("text", "why"),
    [
        ("RETC=99999|EMSG=帳號錯誤", "代碼 99999 帳號錯誤"),
        (EQUITY_TEXT.replace("|ALL_MM=26900.00", ""), "ALL_MM"),
        (EQUITY_TEXT.replace("EQUITY=123,456.00", "EQUITY=abc"), "不是數字"),
        (EQUITY_TEXT + "|EQUITY=1", "不只一次"),
    ],
)
def test_ac1_a_bad_equity_answer_raises(text: str, why: str) -> None:
    with pytest.raises(YuantaFormatError, match=why):
        parse_equity(text)


def test_ac1_open_lots_from_the_total_and_no_data_means_zero() -> None:
    assert parse_open_lots(EMPTY_POSITION) == 0
    assert parse_open_lots("RETC=00000|EMSG=查詢完成|TOTAL_OFF_POSITION=2|BS=B|OFF_POSITION=2") == 2
    with pytest.raises(YuantaFormatError, match="TOTAL_OFF_POSITION"):
        parse_open_lots("RETC=00000|EMSG=查詢完成")
    with pytest.raises(YuantaFormatError, match="失敗"):
        parse_open_lots("RETC=00001|EMSG=系統忙碌")


# ---- AC2 寫成檔、送上雲端的那一列


def test_ac2_the_snapshot_masks_the_account_and_the_row_refuses_a_bare_one() -> None:
    snap = snapshot(NOW, "9808611", "P06", parse_equity(EQUITY_TEXT), 0, NOW, None)
    assert snap["account"] == "****611" and snap["ok"] and snap["numbers"]["equity"] == 123456.0
    account, payload, updated = account_row(json.dumps(snap))
    assert (account, updated) == ("****611", NOW.isoformat()) and "9808611" not in payload
    bare = {**snap, "account": "9808611"}
    with pytest.raises(ValueError, match="沒有遮起來"):
        account_row(json.dumps(bare))
    with pytest.raises(ValueError, match="版本"):
        account_row(json.dumps({**snap, "schema": 99}))
    with pytest.raises(ValueError, match="時區"):
        snapshot(NOW.replace(tzinfo=None), "9808611", "P06", None, None, None, "x")


# ---- AC3 一輪：登入 → 查 → 登出 → 寫檔；查不到時留著上一次的數字


class AccountControl(FakeControl):
    """假的元件，多回答權益數與未平倉查詢。"""

    def __init__(self, inbox: Any) -> None:
        super().__init__(inbox)
        self.answers = {"FA003": EQUITY_TEXT, "FA001": EMPTY_POSITION}
        self.queried: list[str] = []

    def UserDefinsFunc(self, params: str, work_id: str) -> int:
        func = params.split("|", 1)[0].removeprefix("Func=")
        self.queried.append(params)
        text = self.answers[func]
        self.pending.append(lambda: self.inbox.OnUserDefinsFuncResult(None, 1, text, work_id))
        return 100


def watch_for(tmp_path: Path) -> tuple[AccountWatch, AccountControl, list[datetime]]:
    bench = Bench()
    control = AccountControl(bench.inbox)
    bench.control = control
    bench.link._control = control
    times = [NOW]
    watch = AccountWatch(
        bench.link, CFG, (USER_ID, PASSWORD), tmp_path / ACCOUNT_NAME, lambda: times[-1]
    )
    return watch, control, times


def test_ac3_one_round_logs_in_queries_logs_out_and_writes_the_file(tmp_path: Path) -> None:
    watch, control, _ = watch_for(tmp_path)
    assert watch.step() is None
    assert control.logged_out and control.sent == []  # 一筆委託都沒送
    assert control.queried == [
        "Func=FA003|bhno=F00|acno=9808900|suba=|type=1|currency=TWD",
        "Func=FA001|bhno=F00|acno=9808900|suba=|kind=A|FC=N",
    ]
    snap = json.loads((tmp_path / ACCOUNT_NAME).read_text(encoding="utf-8"))
    assert snap["ok"] and snap["account"] == "****900" and snap["open_lots"] == 0
    assert snap["numbers"]["available"] == 88456.0 and snap["checked_at"] == NOW.isoformat()


def test_ac3_a_failed_round_keeps_the_last_numbers_and_never_shows_the_password(
    tmp_path: Path,
) -> None:
    watch, control, times = watch_for(tmp_path)
    watch.step()
    times.append(NOW + timedelta(minutes=5))
    control.logon_status = 5
    error = watch.step()
    assert error is not None and "密碼錯誤" in error
    snap = json.loads((tmp_path / ACCOUNT_NAME).read_text(encoding="utf-8"))
    assert not snap["ok"] and "密碼錯誤" in snap["error"]
    assert snap["numbers"]["equity"] == 123456.0 and snap["checked_at"] == NOW.isoformat()
    assert snap["updated_at"] == times[-1].isoformat()
    text = (tmp_path / ACCOUNT_NAME).read_text(encoding="utf-8")
    assert PASSWORD not in text and USER_ID not in text


def test_ac3_a_bad_answer_still_logs_out(tmp_path: Path) -> None:
    watch, control, _ = watch_for(tmp_path)
    control.answers["FA003"] = "RETC=12345|EMSG=暫停服務"
    assert "暫停服務" in (watch.step() or "")
    assert control.logged_out
    assert json.loads((tmp_path / ACCOUNT_NAME).read_text(encoding="utf-8"))["numbers"] is None


# ---- AC4 中繼程式把檔送上去（有變才送），表的定義跟網站一字不差


class FakeAccounts:
    def __init__(self) -> None:
        self.rows: list[tuple[str, str, str]] = []

    def ensure_account(self) -> None:
        pass

    def push_account(self, row: tuple[str, str, str]) -> None:
        self.rows.append(row)


def test_ac4_the_relay_pushes_the_account_file_when_it_changes(tmp_path: Path) -> None:
    from test_a011_relay import FakeDb

    accounts = FakeAccounts()
    file = tmp_path / ACCOUNT_NAME
    relay = Relay(FakeDb(), "sim", tmp_path, 2.0, account=file, accounts=accounts)
    assert not relay.step(NOW).account_pushed  # 還沒有檔
    file.write_text(json.dumps(snapshot(NOW, "9808611", "P06", None, None, None, "x")), "utf-8")
    assert relay.step(NOW).account_pushed and accounts.rows[0][0] == "****611"
    assert not relay.step(NOW).account_pushed  # 沒變就不再送
    file.write_text("{}", "utf-8")
    report = relay.step(NOW)
    assert not report.ok and "帳戶檔的內容不對" in (report.error or "")


def test_ac4_the_table_definition_matches_the_website() -> None:
    ts = (Path(__file__).parents[1] / "web/functions/_lib/autotrade_account.ts").read_text("utf-8")
    for statement in ACCOUNT_DDL:
        assert f"'{statement}'" in ts or f'"{statement}"' in ts, statement


# ---- AC5 agent 多開一支、中繼程式帶上檔名；設定檔


def test_ac5_the_agent_adds_the_account_child_only_when_asked(tmp_path: Path) -> None:
    cfg = parse_config(tomllib.loads(CONFIG_PATH.read_text(encoding="utf-8")))
    assert cfg.agent is not None
    setup = AgentSetup("py", CONFIG_PATH, tmp_path, "none", "sim", "DSN", "TICKS", account=True)
    plan = day_plan(setup, cfg.agent, time(13, 45), date(2026, 12, 4))
    names = [child.name for child in plan.children]
    assert names[-1] == "account" and len(names) == 6
    account = plan.children[-1].args
    target = str(plan.folder / ACCOUNT_NAME)
    assert account[account.index("--out") + 1] == target
    relay = next(child.args for child in plan.children if child.name == "relay")
    assert relay[relay.index("--account") + 1] == target
    without = day_plan(
        AgentSetup("py", CONFIG_PATH, tmp_path, "none", "sim", "DSN", "TICKS"),
        cfg.agent,
        time(13, 45),
        date(2026, 12, 4),
    )
    assert "account" not in [child.name for child in without.children]
    assert all("--account" not in child.args for child in without.children)


def test_ac5_the_shipped_settings_and_bad_values() -> None:
    raw = tomllib.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    cfg = parse_config(raw).account
    assert cfg is not None and cfg.host == "api.yuantafutures.com.tw" and cfg.account is None

    def with_account(**changes: object) -> dict[str, Any]:
        return {**raw, "account": {**raw["account"], **changes}}

    for changes, why in (
        ({"port": "x"}, "port"),
        ({"wait_s": 0}, "大於 0"),
        ({"every_s": 60.0}, "every_s"),  # 比一輪最久的時間（30＋2×20）還短
        ({"account": "abc"}, "末幾碼"),
    ):
        with pytest.raises(ConfigError, match=why):
            parse_config(with_account(**changes))
    assert parse_config(with_account(account="611")).account.account == "611"  # type: ignore[union-attr]
    assert parse_config({k: v for k, v in raw.items() if k != "account"}).account is None


def test_ac5_the_command_refuses_inside_a_repository_before_touching_the_component(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / ".git").mkdir()
    monkeypatch.chdir(tmp_path)

    def no_link() -> Any:
        raise AssertionError("不該建立元件")

    monkeypatch.setattr(cli, "open_link", no_link)
    with pytest.raises(ConfigError, match="程式庫以外"):
        cli.run_account(CONFIG_PATH, tmp_path / ACCOUNT_NAME, None, True)


def test_ac5_the_packaged_build_moves_to_its_own_folder_before_the_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    data = repo / "data"
    data.mkdir()
    install = tmp_path / "install"
    install.mkdir()
    monkeypatch.chdir(data)  # agent 開它時的工作資料夾在程式庫底下
    monkeypatch.setattr(cli, "is_frozen", lambda: True)
    monkeypatch.setattr("sys.executable", str(install / "twquant-agent.exe"))
    for name in ("YUANTA_ID", "YUANTA_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(ConfigError, match="YUANTA_ID"):  # 過了程式庫那一關，停在帳密
        cli.run_account(CONFIG_PATH, data / ACCOUNT_NAME, None, True)
    assert Path.cwd() == install / cli.YUANTA_WORKDIR


def test_ac1_open_lots_carry_a_sign_and_never_guess_the_side() -> None:
    """2026-12-07：空單 1 口被讀成多單 1 口，程式朝反方向平倉。"""
    head = "RETC=00000|TIME=100228|EMSG=查詢完成|TOTAL_OFF_POSITION="
    assert parse_open_lots(head + "1|SYMB=TMFL6|BS=S|OFF_POSITION=1|PRICE=39431") == -1
    assert parse_open_lots(head + "1|SYMB=TMFL6|BS=B|OFF_POSITION=1|PRICE=39476") == 1
    two = head + "3|SYMB=TMFL6|BS=B|OFF_POSITION=1|SYMB=TMFL6|BS=S|OFF_POSITION=2"
    assert parse_open_lots(two) == -1  # 多筆：各算各的方向
    for bad, why in (
        (head + "1", "不猜"),  # 沒有每一筆的買賣別
        (head + "1|BS=X|OFF_POSITION=1", "不猜"),  # 認不得的買賣別
        (head + "2|BS=B|OFF_POSITION=1", "對不上"),  # 加起來跟合計不一樣
        (head + "1|BS=B|OFF_POSITION=x", "不是數字"),
    ):
        with pytest.raises(YuantaFormatError, match=why):
            parse_open_lots(bad)


# 2026-12-09 真單買進 1 口之後元大回的原文——紀錄只留了前 300 個字，最後一欄（MATCH_B_PRICE）被切掉
HELD_LONG_RECORDED = (
    "RETC=00000|TIME=091715|EMSG=查詢完成 (1)|TOTAL_OFF_POSITION=1|SYMB=TMFL6|CURR=0|KIND=F"
    "|EXCHANGE=TIMEX|COMMODX=TMFL6|ID=TMFL6|SUB_NO=0|COMMODITY=FITM|COMNAME_V=微台指 202612"
    "|MONTH=202612|CP=F|STRIKE_PRICE=0.00|LAST_PRICE=38683.0000|NET_LOTS_B=1"
    "|OPEN_B_PRICE=38671.0000|OPEN_B=0|ORDER_B=1|MATCH_B=1|MATCH_B_PR"
)
# 被切掉之後的欄位還沒看過原文：照元大文件的欄位表（賣方淨部位 NET_LOTS_S…）補的
SELL_TAIL = "ICE=38671.0000|NET_LOTS_S=0|OPEN_S_PRICE=0.0000|OPEN_S=0|ORDER_S=0|MATCH_S=0"


def test_ac1_open_lots_read_the_reply_yuanta_really_sends() -> None:
    """2026-12-09：有部位時元大回的是買方／賣方淨部位（NET_LOTS_B／NET_LOTS_S），沒有 BS 與 OFF_POSITION；
    程式讀不懂就丟例外，交易程式當掉、看門程式也平不了倉，1 口多單 14 分鐘沒有人顧。"""
    assert parse_open_lots(HELD_LONG_RECORDED) == 1
    assert parse_open_lots(HELD_LONG_RECORDED + SELL_TAIL) == 1
    short = (
        (HELD_LONG_RECORDED + SELL_TAIL)
        .replace("NET_LOTS_B=1", "NET_LOTS_B=0")
        .replace("NET_LOTS_S=0", "NET_LOTS_S=1")
    )
    assert parse_open_lots(short) == -1
    head = "RETC=00000|TIME=091715|EMSG=查詢完成 (1)|TOTAL_OFF_POSITION="
    assert parse_open_lots(head + "1|SYMB=TMFL6|NET_LOTS_S=1") == -1  # 只給賣方那一欄
    for bad, why in (
        (head + "1|SYMB=TMFL6|NET_LOTS_B=0|NET_LOTS_S=0", "不猜"),  # 說有 1 口，兩邊卻都是 0
        (head + "1|SYMB=TMFL6|NET_LOTS_B=1|NET_LOTS_S=1", "同時有多單與空單"),
        (head + "3|SYMB=TMFL6|NET_LOTS_B=1|NET_LOTS_S=0", "對不上"),
        (head + "1|SYMB=TMFL6|NET_LOTS_B=x|NET_LOTS_S=0", "不是數字"),
        (head + "1|SYMB=TMFL6|NET_LOTS_B=-1|NET_LOTS_S=0", "不是數字"),  # 淨部位不會是負的
    ):
        with pytest.raises(YuantaFormatError, match=why):
            parse_open_lots(bad)
