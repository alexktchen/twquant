"""元大帳戶的餘額（A-026）：定時登入元大查權益數與未平倉，寫成一個檔，給網站與桌面程式看。**只查詢，不下單。**

這一支是純的部分：拆元大回來的字串、組要寫的檔、組要送上雲端的那一列。跟元件講話的迴圈在 cli（`account` 指令）。
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from autotrade.broker.yuanta import YuantaFormatError
from autotrade.model import require_taipei

ACCOUNT_NAME = "account.json"  # 每天的資料夾裡；中繼程式送上雲端、桌面程式讀
SCHEMA = 1
OK_CODE = "00000"
NO_DATA = "查無資料"  # 未平倉查詢沒有部位時的 EMSG（2026-12-03 實測：「查無資料 (0)」）
KEEP_DIGITS = 3
# 權益數查詢（FA003）要留下來的欄位：元大的欄位名 → 我們的名字（說明文件「一般通用查詢」）
EQUITY_FIELDS = {
    "EQUITY": "equity",  # 權益數
    "CANUSE_MARGIN": "available",  # 可運用保證金
    "CANDRAW_MARGIN": "withdrawable",  # 可動用（出金）保證金
    "ALL_IM": "initial_margin",  # 原始保證金（目前部位要的）
    "ALL_MM": "maintenance_margin",  # 維持保證金
    "ALL_RISK_RATE": "risk_rate",  # 風險指標（%）
    "FLOAT_MARGIN": "open_pnl",  # 未沖銷期貨浮動損益
    "GRANTAL": "closed_pnl",  # 本日期貨平倉損益淨額
    "COMMISSION_ALL": "commission",  # 手續費
    "TAX_RATE": "tax",  # 期交稅
    "BALANCE": "balance",  # 本日餘額
    "CALL_MARGIN": "margin_call",  # 追繳保證金
    "ORDER_IM": "order_margin",  # 委託保證金
}
# 送上雲端：一個帳號一列（帳號只留末幾碼）。跟網站 web/functions/_lib/autotrade_account.ts 的 ACCOUNT_DDL 一字不差。
ACCOUNT_DDL: tuple[str, ...] = (
    "CREATE SCHEMA IF NOT EXISTS web",
    "CREATE TABLE IF NOT EXISTS web.autotrade_account (account text PRIMARY KEY, "
    "payload jsonb NOT NULL, updated_at timestamptz NOT NULL)",
    "ALTER TABLE web.autotrade_account ENABLE ROW LEVEL SECURITY",
)
ACCOUNT_UPSERT = (
    "INSERT INTO web.autotrade_account (account, payload, updated_at) VALUES (%s, %s, %s) "
    "ON CONFLICT (account) DO UPDATE SET payload = EXCLUDED.payload, updated_at = EXCLUDED.updated_at"
)


def mask(number: str) -> str:
    """帳號只露最後幾碼。"""
    return "*" * max(len(number) - KEEP_DIGITS, 0) + number[-KEEP_DIGITS:]


OPEN_SIDES = {"B": 1, "S": -1}  # 未平倉查詢每一筆的買賣別（BS）：買＝多單、賣＝空單
NET_LOTS_BUY, NET_LOTS_SELL = "NET_LOTS_B", "NET_LOTS_S"  # 合計查詢每個商品一筆：買方／賣方淨部位


def query_fields(text: str) -> dict[str, str]:
    """通用查詢回來的「欄位=值|欄位=值|…」。同一個欄位出現兩次（多筆）就 raise——這裡只收一筆的查詢。"""
    fields: dict[str, str] = {}
    for item in text.split("|"):
        key, sep, value = item.partition("=")
        key = key.strip()
        if not sep or not key:
            continue
        if key in fields:
            raise YuantaFormatError(f"查詢結果裡 {key} 出現不只一次：{text[:200]!r}")
        fields[key] = value.strip()
    return fields


def _checked(text: str, what: str, *, empty_ok: bool = False) -> dict[str, str]:
    fields = query_fields(text)
    code = fields.get("RETC", "")
    if code != OK_CODE and not (empty_ok and NO_DATA in fields.get("EMSG", "")):
        raise YuantaFormatError(f"{what}失敗：代碼 {code or '（沒有）'} {fields.get('EMSG', '')}")
    return fields


def parse_equity(text: str) -> dict[str, float]:
    """權益數查詢（FA003，台幣基幣）→ 我們要的那幾個數字（元）。少欄位或不是數字就 raise。"""
    fields = _checked(text, "權益數查詢")
    out: dict[str, float] = {}
    for theirs, ours in EQUITY_FIELDS.items():
        if theirs not in fields:
            raise YuantaFormatError(f"權益數查詢少了 {theirs}：{text[:200]!r}")
        try:
            out[ours] = float(fields[theirs].replace(",", ""))
        except ValueError as exc:
            raise YuantaFormatError(f"權益數查詢的 {theirs} 不是數字：{fields[theirs]!r}") from exc
    return out


def parse_open_lots(text: str) -> int:
    """未平倉查詢（FA001，合計）→ 帶正負號的口數：多單正、空單負。沒有部位時元大回「查無資料」、合計 0。

    2026-12-07：只讀合計口數（TOTAL_OFF_POSITION）時空單 1 口被當成多單 1 口，程式朝反方向平倉。
    所以有部位時一定要從分多空的欄位算，讀不出來就 raise，不猜方向。

    2026-12-09：有部位時元大實際回的是每個商品一筆的買方／賣方淨部位（NET_LOTS_B／NET_LOTS_S），
    沒有 BS 與 OFF_POSITION——那天程式因此讀不懂，交易程式與看門程式都動不了。原文只錄到 MATCH_B_PRICE 為止，
    賣方那幾欄還沒親眼看過（照文件的欄位表），所以少了其中一邊當成那一邊 0 口，再跟合計核對。
    BS／OFF_POSITION 是文件「明細」查詢的寫法，留著。
    """
    pairs = [
        (key.strip(), value.strip())
        for key, sep, value in (item.partition("=") for item in text.split("|"))
        if sep and key.strip()
    ]
    first: dict[str, str] = {}
    for key, value in pairs:
        first.setdefault(key, value)
    code = first.get("RETC", "")
    if code != OK_CODE and NO_DATA not in first.get("EMSG", ""):
        raise YuantaFormatError(
            f"未平倉查詢失敗：代碼 {code or '（沒有）'} {first.get('EMSG', '')}"
        )
    total_text = first.get("TOTAL_OFF_POSITION")
    if total_text is None:
        raise YuantaFormatError(f"未平倉查詢沒有 TOTAL_OFF_POSITION：{text[:200]!r}")

    def numbers(name: str) -> list[int]:
        return [int(float(value)) for key, value in pairs if key == name]

    try:
        total = int(float(total_text))
        lots = numbers("OFF_POSITION")
        bought, sold = numbers(NET_LOTS_BUY), numbers(NET_LOTS_SELL)
    except ValueError as exc:
        raise YuantaFormatError(f"未平倉查詢的口數不是數字：{text[:300]!r}") from exc
    if total == 0:
        return 0
    if bought or sold:
        return _net_lots(total, bought, sold, text)
    sides = [value for key, value in pairs if key == "BS"]
    if not sides or len(sides) != len(lots) or any(side not in OPEN_SIDES for side in sides):
        raise YuantaFormatError(
            f"未平倉查詢有 {total} 口，但讀不出每一筆的買賣別與口數（不猜是多單還是空單）：{text[:300]!r}"
        )
    if sum(lots) != total:
        raise YuantaFormatError(
            f"未平倉查詢每一筆加起來 {sum(lots)} 口，跟合計 {total} 口對不上：{text[:300]!r}"
        )
    return sum(OPEN_SIDES[side] * qty for side, qty in zip(sides, lots, strict=True))


def _net_lots(total: int, bought: list[int], sold: list[int], text: str) -> int:
    """買方／賣方淨部位 → 帶正負號的口數。跟合計核對不過、或兩邊同時有部位（帳只記一個方向）就 raise。"""
    if any(qty < 0 for qty in bought + sold):
        raise YuantaFormatError(f"未平倉查詢的口數不是數字（淨部位是負的）：{text[:300]!r}")
    long_lots, short_lots = sum(bought), sum(sold)
    if long_lots == 0 and short_lots == 0:
        raise YuantaFormatError(
            f"未平倉查詢說有 {total} 口，買方、賣方淨部位卻都是 0（不猜是多單還是空單）：{text[:300]!r}"
        )
    if long_lots and short_lots:
        raise YuantaFormatError(
            f"未平倉查詢同時有多單與空單（多 {long_lots} 口、空 {short_lots} 口），"
            f"程式的帳只記一個方向：{text[:300]!r}"
        )
    # 合計是「口數」還是「筆數」只在 1 口時看過（兩種都是 1），所以兩種都認
    rows = max(len(bought), len(sold))
    if total not in (long_lots + short_lots, rows):
        raise YuantaFormatError(
            f"未平倉查詢的淨部位（多 {long_lots} 口、空 {short_lots} 口、{rows} 筆）"
            f"跟合計 {total} 對不上：{text[:300]!r}"
        )
    return long_lots - short_lots


def snapshot(
    now: datetime,
    account: str,
    branch: str,
    numbers: Mapping[str, float] | None,
    open_lots: int | None,
    checked_at: datetime | None,
    error: str | None,
) -> dict[str, Any]:
    """要寫進 account.json 的內容。numbers／open_lots／checked_at 是最後一次查成功的；error 是這一次的問題。"""
    now = require_taipei(now, "account snapshot 的 now")
    return {
        "schema": SCHEMA,
        "broker": "yuanta",
        "account": mask(account),
        "branch": branch,
        "updated_at": now.isoformat(),
        "ok": error is None,
        "error": error,
        "checked_at": None
        if checked_at is None
        else require_taipei(checked_at, "checked_at").isoformat(),
        "numbers": None if numbers is None else dict(numbers),
        "open_lots": open_lots,
    }


def account_row(text: str) -> tuple[str, str, str]:
    """account.json 的內容 → 資料表的一列（帳號末碼、內容、更新時間）；格式不對就 raise。"""
    snap = json.loads(text)
    if not isinstance(snap, dict):
        raise ValueError(f"帳戶檔要是一個 JSON 物件，拿到 {type(snap).__name__}")
    if snap.get("schema") != SCHEMA:
        raise ValueError(f"帳戶檔的版本是 {snap.get('schema')!r}，這支程式只認得 {SCHEMA}")
    account = str(snap.get("account", ""))
    if not account.startswith("*") and len(account) > KEEP_DIGITS:
        raise ValueError("帳戶檔裡的帳號沒有遮起來，不送上雲端")
    updated = require_taipei(datetime.fromisoformat(str(snap["updated_at"])), "updated_at")
    return account, text, updated.isoformat()
