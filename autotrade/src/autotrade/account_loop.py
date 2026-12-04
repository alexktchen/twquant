"""元大帳戶的餘額（A-026）：每隔一段時間登入元大、查權益數與未平倉、登出，寫成 account.json。**只查詢，不下單。**

查不到（連不上、登入被拒、逾時、格式不對）不讓程式結束：檔裡留著最後一次查到的數字，標上這次的問題，下一輪再試。
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from autotrade.account import parse_equity, parse_open_lots, snapshot
from autotrade.broker.yuanta import Account, YuantaFormatError
from autotrade.broker.yuanta_link import YuantaLink, YuantaLinkError
from autotrade.config import AccountConfig
from autotrade.yuanta_verify import VerifyRefused, pick_account


@dataclass
class AccountWatch:
    """一條連線、一個帳戶。step() 查一輪並寫檔。"""

    link: YuantaLink
    cfg: AccountConfig
    credentials: tuple[str, str]
    out: Path
    clock: Callable[[], datetime]
    account: Account | None = None
    numbers: dict[str, float] | None = None
    open_lots: int | None = None
    checked_at: datetime | None = None
    # 借用別支程式已經登入的連線（真單時的看門程式，A-026／D-238）：不自己登入登出，帳號由外面給。
    # 元大這個帳號同時最多兩條登入（2026-12-04 實測，第三條回 -101），真單開著時交易程式與看門程式就佔滿了。
    shared: bool = False

    def _query(self) -> None:
        if self.shared:
            if self.account is None:
                raise VerifyRefused("借用的連線要先給帳號")
            numbers = parse_equity(self.link.equity(self.account, self.cfg.wait_s)[1])
            self.open_lots = parse_open_lots(
                self.link.open_position(self.account, self.cfg.wait_s)[1]
            )
            self.numbers, self.checked_at = numbers, self.clock()
            return
        user_id, password = self.credentials
        logon = self.link.logon(
            user_id, password, self.cfg.host, self.cfg.port, self.cfg.logon_timeout_s
        )
        try:
            account = pick_account(logon.accounts, self.cfg.account)
            numbers = parse_equity(self.link.equity(account, self.cfg.wait_s)[1])
            lots = parse_open_lots(self.link.open_position(account, self.cfg.wait_s)[1])
        finally:
            self.link.logout()
        self.account, self.numbers, self.open_lots = account, numbers, lots
        self.checked_at = self.clock()

    def step(self) -> str | None:
        """查一輪、寫檔；回傳這一輪的問題（沒問題是 None）。訊息裡不會有帳號或密碼。"""
        error: str | None = None
        try:
            self._query()
        except (YuantaLinkError, YuantaFormatError, VerifyRefused) as exc:
            error = str(exc)
            for secret in self.credentials:
                if secret:
                    error = error.replace(secret, "（不顯示）")
        account = self.account or Account("", "", "")
        snap = snapshot(
            self.clock(),
            account.number,
            account.branch,
            self.numbers,
            self.open_lots,
            self.checked_at,
            error,
        )
        tmp = self.out.with_name(self.out.name + ".tmp")
        tmp.write_text(json.dumps(snap, ensure_ascii=False), encoding="utf-8", newline="\n")
        os.replace(tmp, self.out)
        return error


def run(watch: AccountWatch, *, once: bool, say: Callable[[str], None] = print) -> None:
    """一直查到被中斷。只在「好 ↔ 壞」改變時講一行（第一輪一定講）。"""
    last_ok: bool | None = None
    while True:
        error = watch.step()
        now = watch.clock()
        if (error is None) != last_ok:
            if error is None and watch.numbers is not None:
                say(
                    f"{now:%H:%M:%S} 元大帳戶：權益數 {watch.numbers['equity']:,.0f} 元、"
                    f"可運用保證金 {watch.numbers['available']:,.0f} 元、未平倉 {watch.open_lots} 口"
                )
            else:
                say(f"{now:%H:%M:%S} 元大帳戶查不到：{error}。{watch.cfg.every_s:g} 秒後再試")
        last_ok = error is None
        if once:
            return
        watch.link.wait(lambda: False, watch.cfg.every_s)
