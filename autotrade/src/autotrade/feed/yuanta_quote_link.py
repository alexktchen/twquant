"""元大國內行情（A-008、D-236）的連線與主迴圈：登入行情主機、訂閱近月、把報價做成逐筆接到檔案後面。

**只收行情，不下單。** 行情元件是 32 位元的，所以這一支要用 32 位元的 Python 跑（下單元件是 64 位元，兩邊分開的程序）。
出事（連線斷了、太久沒有報價、格式不對）就丟例外結束，由外面（agent）重開；收盤了就正常結束。

實測過的事（2026-12-03，元件 2.1.2.9）：
- `SetMktLogon(帳號, 密碼, 主機, 埠, 盤別, 0)`、`AddMktReg(代碼, "4", 盤別, 0)`；盤別 1＝日盤、2＝夜盤。說明文件只寫了前四個參數。
- 日盤 443 埠、夜盤 442 埠登得進去；2.1.2.10 版要的 83／446 埠從使用者的電腦連不到，2.1.2.10 連舊埠欄位會錯位，所以用 2.1.2.9。
- 元件會在執行的資料夾寫 `Logs\\<日期>\\*.log`，其中幾個檔有身分證字號：一建立就把記錄關掉，而且一律在 repo 外跑。
"""

from __future__ import annotations

import os
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from autotrade.broker.yuanta_link import YuantaLinkError, host_control, pump_messages
from autotrade.config import YuantaQuoteConfig
from autotrade.feed.yuanta_quote import HEADER_LINE, TickMaker, parse_mkt_all, row_line
from autotrade.model import TAIPEI

PROGID = "YUANTAQUOTE.YuantaQuoteCtrl.1"
INSTALL_HINT = (
    "請用系統管理員的命令提示字元執行 C:\\Windows\\SysWOW64\\regsvr32.exe "
    "C:\\Yuanta\\QAPI\\2.1.2.9\\YuantaQuote_v2.1.2.9.ocx（而且要用 32 位元的 Python）"
)
LOGON_OK = 2
SNAPSHOT_AND_UPDATES = "4"  # 註冊方式：當時最新＋之後所有更新
NO_MAP = 0
LOG_OFF = 0


@dataclass
class QuoteInbox:
    """元件丟回來的事件。事件名稱是元大定的，comtypes 照名字找函式。"""

    clock: Callable[[], datetime] = lambda: datetime.now(TAIPEI)
    statuses: list[tuple[int, str]] = field(default_factory=list)
    reg_errors: list[tuple[str, ...]] = field(default_factory=list)
    quotes: deque[tuple[datetime, tuple[object, ...]]] = field(default_factory=deque)

    def OnMktStatusChange(self, this: object, status: int, msg: object, *rest: object) -> None:
        """連線狀態。"""
        self.statuses.append((int(status), "" if msg is None else str(msg)))

    def OnRegError(self, this: object, *values: object) -> None:
        """訂閱失敗。"""
        self.reg_errors.append(tuple(str(v) for v in values))

    def OnGetMktAll(self, this: object, *values: object) -> None:
        """一次報價（最後一個參數是盤別，不要）。"""
        self.quotes.append((self.clock(), values[:-1]))


MONDAY, SATURDAY, SUNDAY = 0, 5, 6  # date.weekday()


@dataclass(frozen=True)
class Session:
    """現在要連哪一盤。"""

    name: str  # 日盤／夜盤
    port: str
    req_type: int
    ends: datetime


def session_at(now: datetime, cfg: YuantaQuoteConfig) -> Session | None:
    """現在是哪一盤（含開盤前、收盤後的一點緩衝）；兩盤之間、週末回 None。夜盤跨過半夜。

    週末：週六凌晨是週五夜盤的後半、照連；週六白天起到週一日盤前都沒有盤
    （不擋的話元件連上了沒報價、被當成斷線一直重登，會撞到元大的登入上限）。國定假日這裡不知道。
    """
    clock, today = now.timetz().replace(tzinfo=None), now.date()
    weekday = today.weekday()

    def at(day: Any, t: Any) -> datetime:
        return datetime.combine(day, t, tzinfo=TAIPEI)

    if cfg.day_start <= clock < cfg.day_end:
        if weekday >= SATURDAY:
            return None
        return Session("日盤", cfg.day_port, cfg.day_req_type, at(today, cfg.day_end))
    if clock >= cfg.night_start:
        if weekday >= SATURDAY:
            return None
        return Session(
            "夜盤", cfg.night_port, cfg.night_req_type, at(today + timedelta(days=1), cfg.night_end)
        )
    if clock < cfg.night_end:
        if weekday in (SUNDAY, MONDAY):  # 前一晚（週六、週日）沒有夜盤
            return None
        return Session("夜盤", cfg.night_port, cfg.night_req_type, at(today, cfg.night_end))
    return None


def next_session_start(now: datetime, cfg: YuantaQuoteConfig) -> datetime:
    """兩盤之間：下一盤幾點開始連。週末跳到週一日盤。"""
    clock, today = now.timetz().replace(tzinfo=None), now.date()
    if today.weekday() < SATURDAY:
        if clock < cfg.day_start:
            return datetime.combine(today, cfg.day_start, tzinfo=TAIPEI)
        if clock < cfg.night_start:
            return datetime.combine(today, cfg.night_start, tzinfo=TAIPEI)
    day = today + timedelta(days=1)
    while day.weekday() >= SATURDAY:
        day += timedelta(days=1)
    return datetime.combine(day, cfg.day_start, tzinfo=TAIPEI)


LOGON_LIMIT_TEXT = "登入上限"  # 元大拒絕登入時的訊息「超過登入上限!」；只有這一種才值得等很久


def wait_after_refusal(
    why: str,
    wait_s: float,
    now: Callable[[], datetime],
    sleep: Callable[[float], None],
    say: Callable[[str], None],
    step_s: float = 30.0,
) -> None:
    """登入被拒絕之後先等一段時間再讓 agent 重開：馬上重登只會一直被拒絕（還可能讓上限更久才解除）。"""
    # 其他的登入失敗（例如剛登出馬上重登的「登入失敗!」，2026-12-07 兩次都是 20 秒後就登得進去）
    # 不等：交給 agent 幾秒後重開
    if wait_s <= 0 or LOGON_LIMIT_TEXT not in why:
        return
    until = now() + timedelta(seconds=wait_s)
    say(f"{now():%H:%M:%S} {why}。先不重登，等到 {until:%H:%M:%S} 再試（一直重登只會繼續被拒絕）")
    while (left := (until - now()).total_seconds()) > 0:
        sleep(min(step_s, left))


@dataclass
class QuoteFeed:
    """一條行情連線＋一個輸出檔。"""

    ctrl: Any
    inbox: QuoteInbox
    pump: Callable[[Callable[[], bool], float], bool]
    out: Path
    say: Callable[[str], None] = print
    written: int = 0

    def logon(
        self, user: str, password: str, host: str, session: Session, timeout_s: float
    ) -> None:
        """登入行情主機；被拒絕、逾時都 raise（訊息裡沒有帳密）。"""
        seen = len(self.inbox.statuses)
        self.ctrl.SetMktLogon(user, password, host, session.port, session.req_type, NO_MAP)

        def done() -> bool:
            return any(s == LOGON_OK or s < 0 for s, _ in self.inbox.statuses[seen:])

        if not self.pump(done, timeout_s):
            raise YuantaLinkError(
                f"{timeout_s:.0f} 秒內沒有登入行情主機 {host}:{session.port}（{session.name}）"
            )
        status, msg = next((s, m) for s, m in self.inbox.statuses[seen:] if s == LOGON_OK or s < 0)
        if status != LOGON_OK:
            raise YuantaLinkError(f"行情登入失敗：{status} {msg}")

    def subscribe(self, symbol: str, session: Session) -> None:
        """訂閱一個商品。"""
        ret = int(self.ctrl.AddMktReg(symbol, SNAPSHOT_AND_UPDATES, session.req_type, NO_MAP))
        if ret != 0:
            raise YuantaLinkError(
                f"訂閱 {symbol} 失敗：回傳 {ret}（1＝代碼長度不對、2＝方式不對、3＝還沒連上）"
            )

    def prepare(self) -> None:
        """輸出檔沒有就建一個只有欄位名稱的；有的話最後一行一定要完整。"""
        if not self.out.exists():
            self.out.write_text(HEADER_LINE, encoding="utf-8", newline="\n")
            return
        raw = self.out.read_bytes()
        if raw and not raw.endswith(b"\n"):
            raise ValueError(f"{self.out} 最後一行沒有寫完，請先檢查這個檔案")
        if not raw.decode("utf-8").startswith(HEADER_LINE):
            raise ValueError(f"{self.out} 的欄位不是 {HEADER_LINE.strip()}")

    def drain(self, maker: TickMaker) -> int:
        """把收到的報價做成逐筆、接到檔案後面；回傳這次寫了幾筆。"""
        lines = []
        while self.inbox.quotes:
            received, values = self.inbox.quotes.popleft()
            row = maker.feed(parse_mkt_all(values, received))
            if row is not None:
                lines.append(row_line(row))
        if lines:
            with self.out.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write("".join(lines))
                fh.flush()
                os.fsync(fh.fileno())
            self.written += len(lines)
        return len(lines)


def run(
    feed: QuoteFeed,
    maker: TickMaker,
    session: Session,
    stale_s: float,
    poll_s: float,
    clock: Callable[[], datetime],
    stop_at: datetime | None = None,
) -> None:
    """跟著行情一直寫到這一盤結束（或 stop_at）。連線斷了、太久沒有報價就 raise，讓外面重開。"""
    feed.prepare()
    last_quote = clock()
    seen_status = len(feed.inbox.statuses)
    end = session.ends if stop_at is None else min(session.ends, stop_at)
    while clock() < end:
        feed.pump(lambda: bool(feed.inbox.quotes), poll_s)
        now = clock()
        if feed.inbox.quotes:
            last_quote = now
            feed.drain(maker)
        for status, msg in feed.inbox.statuses[seen_status:]:
            if status < 0:
                raise YuantaLinkError(f"行情連線斷了：{status} {msg}")
        seen_status = len(feed.inbox.statuses)
        if (now - last_quote).total_seconds() > stale_s:
            raise YuantaLinkError(f"{stale_s:.0f} 秒沒有收到任何報價（{session.name}）")


def open_feed(out: Path, say: Callable[[str], None]) -> tuple[QuoteFeed, tuple[object, ...]]:
    """建立行情元件（看不見的視窗裡）、關掉它的記錄檔。只建立，不連線。"""
    inbox = QuoteInbox()
    ctrl, keep = host_control(PROGID, INSTALL_HINT, inbox)
    ctrl.SetLog(LOG_OFF, LOG_OFF)  # 記錄檔裡有身分證字號
    ctrl.SetDetailLog(LOG_OFF, LOG_OFF)
    return QuoteFeed(ctrl, inbox, pump_messages, out, say), (ctrl, *keep)
