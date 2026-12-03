"""元大驗證指令（A-009 第二段、D-233）：在正式帳戶掛 1 口很遠的買進限價單，收回報、刪掉。

**這一支會送出真的委託。** 目的是把文件沒寫清楚的事問出來：微台的商品代碼元大收不收、送單成功時回傳什麼、
回報怎麼對回原委託、查詢回來長什麼樣。自動交易不經過這裡。

防呆是寫死的，不是設定：只買進、只 1 口、只限價當日有效；參考價只從富邦當天錄的逐筆讀，太舊就不送；
送出前要有人在鍵盤上打出畫面上的委託價；刪單沒有等到確認，最後會明講「可能還掛著」。
"""

from __future__ import annotations

import math
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path

from autotrade.broker.yuanta import (
    BUY_SELL,
    DEAL_FIELDS,
    FCODE_NEW,
    REPORT_FIELDS,
    TS_ACCEPTED,
    TS_CANCELLED,
    TS_REJECTED,
    Account,
    ReportBook,
    SendFields,
    YuantaFormatError,
    cancel_order,
    describe,
    new_order,
)
from autotrade.broker.yuanta_link import (
    SCOPE_CANCELLABLE,
    SCOPE_TODAY,
    STATUS_ALL,
    STATUS_WORKING,
    Logon,
    YuantaLink,
    YuantaLinkError,
)
from autotrade.config import YuantaConfig, YuantaVerifyConfig
from autotrade.model import OrderRequest, Side

VERIFY_QTY = 1  # 驗證只送 1 口
VERIFY_SIDE = Side.BUY  # 只買進：掛在市價下面的買單不會去吃別人的賣單
REST_COND = "R"  # 當日有效：要掛著才驗得到刪單
LIMIT_TYPE = "L"
VERIFY_ID = "verify"
KEEP_DIGITS = 3  # 帳號只露最後幾碼
ROW_START = "Omkt"  # 查詢結果裡每一筆的第一個欄位
ENV_ID, ENV_PASSWORD = "YUANTA_ID", "YUANTA_PASSWORD"


class VerifyRefused(RuntimeError):
    """條件不符，不送。"""


@dataclass
class Verdict:
    """驗證的結果。"""

    sent: bool = False  # 委託有交給元大
    accepted: bool = False  # 元大（交易所）收了這筆委託
    rejected: bool = False  # 被拒絕
    cancelled: bool = False  # 刪單確認了
    filled: bool = False  # 成交了（不該發生）
    may_rest: bool = False  # 委託還掛著、或沒辦法確定它不在了，要人去看
    rest_note: str = ""  # 為什麼這樣判斷
    answers: list[str] = field(default_factory=list)  # 問出來的事，一行一件


def last_trade(path: Path) -> tuple[datetime, float]:
    """行情中繼寫的檔（t,price,size,bid,ask）最後一筆的時間與成交價。"""
    if not path.is_file():
        raise VerifyRefused(f"找不到今天的行情檔：{path}（agent 沒開，或今天沒有在錄）")
    with path.open(encoding="utf-8") as fh:
        next(fh, None)  # 欄位名稱
        tail = deque((line for line in fh if line.strip()), maxlen=1)
    if not tail:
        raise VerifyRefused(f"行情檔裡還沒有任何一筆：{path}")
    parts = tail[0].strip().split(",")
    try:
        return datetime.fromisoformat(parts[0]), float(parts[1])
    except (IndexError, ValueError) as exc:
        raise VerifyRefused(f"行情檔最後一筆讀不懂：{tail[0]!r}") from exc


def far_buy_price(last: float, cfg: YuantaVerifyConfig) -> float:
    """比最新成交價低 far_pct、往下取到最小跳動點的買進限價。"""
    return math.floor(last * (1 - cfg.far_pct) / cfg.price_tick) * cfg.price_tick


def require_fresh(now: datetime, ts: datetime, cfg: YuantaVerifyConfig) -> None:
    """最後一筆行情太舊（或時間在未來）就不送：那個價格不能當參考。"""
    age = (now - ts).total_seconds()
    if not 0 <= age <= cfg.fresh_s:
        raise VerifyRefused(
            f"最後一筆行情是 {ts:%H:%M:%S}，離現在 {age:.0f} 秒，超過 {cfg.fresh_s:.0f} 秒。"
            "沒有新的參考價就不送（只能在日盤、行情有在錄的時候驗）"
        )


def verify_order(
    now: datetime, last: float, ycfg: YuantaConfig, vcfg: YuantaVerifyConfig, account: Account
) -> SendFields:
    """驗證用的那一筆委託：買進 1 口、限價、當日有效，價格比最新成交價低一大截。"""
    req = OrderRequest(
        ts=now,
        symbol=ycfg.product,
        side=VERIFY_SIDE,
        qty=VERIFY_QTY,
        limit_price=far_buy_price(last, vcfg),
        reason="元大驗證",
    )
    fields = replace(new_order(req, ycfg, account), order_cond=REST_COND)
    shape = (fields.fcode, fields.bs_code, fields.qty, fields.price_type, fields.order_cond)
    if shape != (FCODE_NEW, BUY_SELL[VERIFY_SIDE], str(VERIFY_QTY), LIMIT_TYPE, REST_COND):
        raise VerifyRefused(f"組出來的不是「買進 1 口限價當日有效」，不送：{shape}")
    if float(fields.price) > last * (1 - vcfg.min_far_pct):
        raise VerifyRefused(f"委託價 {fields.price} 離最新成交價 {last:g} 不夠遠，不送")
    return fields


def pick_account(accounts: Sequence[Account], suffix: str | None) -> Account:
    """挑期貨帳號：只有一個就用它；不只一個要用帳號末幾碼指定。"""
    if not accounts:
        raise VerifyRefused("登入回來的帳號清單裡沒有期貨帳號")
    matches = [a for a in accounts if suffix is None or a.number.endswith(suffix)]
    if len(matches) != 1:
        tails = "、".join(a.number[-KEEP_DIGITS:] for a in accounts)
        raise VerifyRefused(
            f"期貨帳號有 {len(accounts)} 個（末碼 {tails}），用 --account 給要用的那個的末幾碼"
        )
    return matches[0]


def masker(hide: Mapping[str, str]) -> Callable[[str], str]:
    """把文字裡不該露出來的字串換掉（帳號只留末幾碼、身分證字號整個蓋掉）。"""

    def mask(text: str) -> str:
        for secret, shown in hide.items():
            if secret:
                text = text.replace(secret, shown)
        return text

    return mask


def parse_query_rows(text: str) -> list[dict[str, str]]:
    """查詢結果「欄位=值|欄位=值|…」拆成一筆一筆；每遇到一次 Omkt 就是新的一筆。

    格式是照文件的例子寫的，還沒有對過元大實際回來的東西——所以原文也會整段印出來。
    """
    rows: list[dict[str, str]] = []
    for item in text.split("|"):
        key, sep, value = item.partition("=")
        key = key.strip()
        if not sep or not key:
            continue
        if key == ROW_START or not rows:
            rows.append({})
        rows[-1][key] = value.strip()
    return rows


def _same_price(a: str, b: str) -> bool:
    try:
        return float(a) == float(b)
    except ValueError:
        return False


def looks_like_ours(row: Mapping[str, str], fields: SendFields) -> bool:
    """流水號對不上時，用內容認：同商品、買進、同價、同口數。"""
    return (
        row.get("Symb", "") == fields.fut_no
        and row.get("Buys", "") == fields.bs_code
        and _same_price(row.get("O_Prc", ""), fields.price)
        and row.get("O_Qty", "").strip() == fields.qty
    )


@dataclass
class _Run:
    """一次驗證的過程。"""

    link: YuantaLink
    vcfg: YuantaVerifyConfig
    say: Callable[[str], None]
    mask: Callable[[str], str]
    account: Account
    fields: SendFields
    verdict: Verdict = field(default_factory=Verdict)
    book: ReportBook = field(default_factory=ReportBook)
    seq: str = ""
    order_no: str = ""
    seq_matched: bool | None = None  # 回報的原委託流水號跟送單拿到的一不一樣（None＝還沒看到回報）
    reports_seen: int = 0
    deals_seen: int = 0

    def out(self, text: str) -> None:
        self.say(self.mask(text))

    def take_events(self) -> None:
        """把這段時間元件丟回來的回報講出來，並記下這筆委託走到哪。"""
        inbox = self.link.inbox
        new_reports = inbox.reports[self.reports_seen :]
        self.reports_seen = len(inbox.reports)
        for values in new_reports:
            self.out("  委託回報原文：" + "|".join(values))
            if len(values) != len(REPORT_FIELDS):
                self.out(f"  ※ 欄位數是 {len(values)}，文件寫 {len(REPORT_FIELDS)}，讀不了")
                continue
            row = dict(zip(REPORT_FIELDS, values, strict=True))
            by_seq = bool(self.seq) and row["Oseq_No"].strip() == self.seq
            by_no = bool(self.order_no) and row["Order_No"].strip() == self.order_no
            if not (by_seq or by_no or looks_like_ours(row, self.fields)):
                self.out("  （不是這次送的委託，略過）")
                continue
            self.seq_matched = by_seq if self.seq_matched is None else self.seq_matched or by_seq
            self.order_no = row["Order_No"].strip() or self.order_no
            code = row["Ts_Code"].strip().zfill(2)
            self.out(
                f"  → 我們的委託：狀態 {code} {row['Ts_Msg'].strip()}、委託書號 {self.order_no or '（還沒有）'}、"
                f"未成交 {row['Work_Qty'].strip()}／已取消 {row['Kill_Qty'].strip()}／已成交 {row['Deal_Qty'].strip()}"
                f"、錯誤 {row['Err_Code'].strip()} {row['Err_Msg'].strip()}"
            )
            self.verdict.accepted = self.verdict.accepted or code in TS_ACCEPTED
            self.verdict.rejected = self.verdict.rejected or code in TS_REJECTED
            self.verdict.cancelled = self.verdict.cancelled or code in TS_CANCELLED
            try:
                events = self.book.on_report(values)
            except YuantaFormatError as exc:
                self.out(f"  ※ 我們的回報解析讀不了這一筆：{exc}")
            else:
                names = "、".join(type(event).__name__ for event in events) or "（沒有新的事）"
                self.out(f"  → 我們的回報解析把它當成：{names}")
        new_deals = inbox.deals[self.deals_seen :]
        self.deals_seen = len(inbox.deals)
        for values in new_deals:
            self.out("  成交回報原文：" + "|".join(values))
            row = dict(zip(DEAL_FIELDS, values, strict=False))
            if row.get("Oseq_No", "").strip() == self.seq or looks_like_ours(row, self.fields):
                self.verdict.filled = True
                self.out(
                    "  ※※ 這筆驗證用的委託成交了。這 1 口現在是你的部位，請到元大 App 自己處理。"
                )
        for result_id, result in inbox.results:
            self.out(f"  送單結果事件：編號 {result_id}，內容 {result}")
        inbox.results.clear()

    def wait_for(self, done: Callable[[], bool]) -> bool:
        """邊等邊把回報講出來，直到 done() 為真或等了 wait_s 秒。"""

        def check() -> bool:
            self.take_events()
            return done()

        return self.link.wait(check, self.vcfg.wait_s)

    def working(self) -> tuple[int, list[dict[str, str]]]:
        """查還掛著（可以刪）的委託：（元大說的筆數、其中像是這次送的那幾筆）。"""
        count, text = self.link.orders(
            self.account, STATUS_WORKING, SCOPE_CANCELLABLE, self.vcfg.wait_s
        )
        self.out(f"  還掛著的委託：{count} 筆。原文：{text or '（空）'}")
        rows = parse_query_rows(text)
        return count, [
            row
            for row in rows
            if (self.order_no and row.get("Order_No", "").strip() == self.order_no)
            or looks_like_ours(row, self.fields)
        ]


def _submit_and_cancel(run: _Run) -> None:
    """送出 → 等委託回報 → 刪單 → 等刪單回報。"""
    verdict, fields = run.verdict, run.fields
    verdict.sent = True  # 從這一行起就當成送出去了：元件收下之後回什麼都一樣
    result = run.link.send(fields)
    run.out(f"送單回傳：流水號「{result.seq}」、代碼「{result.code}」、訊息「{result.message}」")
    verdict.answers.append(
        f"送單當下的回傳值：流水號「{result.seq}」、代碼「{result.code}」、訊息「{result.message}」"
    )
    if result.seq:
        run.seq = result.seq
        run.book.sent(result.seq, VERIFY_ID)
    if not result.ok:
        run.out("元大當下就沒有收這筆委託（代碼不是空的也不是 0）。再等一下看有沒有回報…")
    run.wait_for(lambda: verdict.rejected or verdict.cancelled or bool(run.order_no))
    if verdict.rejected or verdict.cancelled:
        return
    if not run.order_no:
        run.out("沒有等到帶委託書號的委託回報，改用查詢找這筆委託…")
        _, found = run.working()
        if found:
            run.order_no = found[0].get("Order_No", "").strip()
    if not run.order_no:
        if result.ok:
            verdict.may_rest = True
            run.out("※ 送出去了，但回報和查詢都找不到這筆委託的委託書號，沒辦法刪單。")
        return
    cancel = cancel_order(fields, run.order_no)
    run.out(f"送出刪單：{describe(cancel)}")
    cancelled = run.link.send(cancel)
    run.out(
        f"刪單回傳：流水號「{cancelled.seq}」、代碼「{cancelled.code}」、訊息「{cancelled.message}」"
    )
    verdict.answers.append(
        f"刪單當下的回傳值：流水號「{cancelled.seq}」、代碼「{cancelled.code}」、訊息「{cancelled.message}」"
    )
    run.wait_for(lambda: verdict.cancelled)


def run_verify(
    link: YuantaLink,
    ycfg: YuantaConfig,
    vcfg: YuantaVerifyConfig,
    credentials: tuple[str, str],
    reference: Callable[[], tuple[datetime, float]],
    confirm: Callable[[str], str],
    say: Callable[[str], None],
    clock: Callable[[], datetime],
    account_suffix: str | None = None,
) -> Verdict:
    """跑一次驗證。reference()＝（最後一筆行情的時間、成交價）；confirm(問句)＝使用者在鍵盤上打的字。"""
    user_id, password = credentials
    ts, last = reference()
    require_fresh(clock(), ts, vcfg)
    say(f"參考價：富邦錄的最後一筆是 {ts:%H:%M:%S} 成交 {last:g}")
    say(f"連線 {vcfg.host}:{vcfg.port} 並登入…")
    logon: Logon = link.logon(user_id, password, vcfg.host, vcfg.port, vcfg.logon_timeout_s)
    try:
        account = pick_account(logon.accounts, account_suffix)
        shown = "*" * max(len(account.number) - KEEP_DIGITS, 0) + account.number[-KEEP_DIGITS:]
        mask = masker({user_id: "（身分證字號）", account.number: shown})
        say(
            f"登入成功。期貨帳號：分公司 {account.branch}、帳號 {shown}、子帳「{account.sub}」；"
            f"憑證序號：{'有' if logon.has_cert else '沒有'}、憑證狀態「{logon.cert_status}」"
        )
        if not logon.has_cert:
            say(
                "※ 登入回報沒有帶憑證序號。下單要憑證，這筆多半會被拒絕（被拒絕沒有損失，也是答案）。"
            )
        fields = verify_order(clock(), last, ycfg, vcfg, account)
        run = _Run(link, vcfg, say, mask, account, fields)
        count, text = link.open_position(account, vcfg.wait_s)
        run.out(f"未平倉查詢：{count} 筆。原文：{text or '（空）'}")
        count, text = link.orders(account, STATUS_ALL, SCOPE_TODAY, vcfg.wait_s)
        run.out(f"今天的委託：{count} 筆。原文：{text or '（空）'}")
        # 送之前先數一次掛著的單：查不了就不送（事後沒辦法確認有沒有清乾淨）
        before, _ = run.working()
        say("")
        say(f"要送出的委託（真的會送到元大）：{describe(fields)}")
        say(
            f"  最新成交價 {last:g}，委託價 {fields.price}，低了 {last - float(fields.price):g} 點"
            f"（{(1 - float(fields.price) / last) * 100:.1f}%）。收到委託回報就馬上刪單。"
        )
        answer = confirm(f"確定要送，請輸入委託價 {fields.price} 再按 Enter（打別的＝不送）：")
        if answer.strip() != fields.price:
            say("沒有送出任何委託。")
            return run.verdict
        ts, last_now = reference()
        require_fresh(clock(), ts, vcfg)
        if float(fields.price) > last_now * (1 - vcfg.min_far_pct):
            raise VerifyRefused(
                f"送出前再看一次：最新成交價變成 {last_now:g}，委託價 {fields.price} 離它不到 "
                f"{vcfg.min_far_pct * 100:g}%，不送"
            )
        verdict = run.verdict
        try:
            _submit_and_cancel(run)
        except (YuantaLinkError, YuantaFormatError) as exc:
            run.out(f"※ 過程中出錯：{exc}")
        except KeyboardInterrupt:
            run.out("※ 收到中斷（Ctrl+C）。委託可能已經送出去了，先查一次再結束。")
        say("最後再查一次有沒有掛著的單…")
        settled = verdict.rejected or verdict.cancelled
        try:
            run.take_events()
            after, resting = run.working()
        except YuantaLinkError as exc:
            run.out(f"※ 最後的查詢失敗：{exc}")
            verdict.may_rest = not settled
            verdict.rest_note = "最後的查詢失敗，而且沒有看到拒絕或刪單的回報"
        else:
            if resting or after > before:
                verdict.may_rest = True
                verdict.rest_note = f"查詢顯示掛著的單從 {before} 筆變成 {after} 筆"
            elif not settled:
                verdict.rest_note = (
                    f"沒有看到拒絕或刪單的回報，但掛著的單沒有變多（{before} → {after} 筆）"
                )
        verdict.answers.insert(
            0,
            f"商品代碼 {fields.fut_no}："
            + (
                "元大收"
                if verdict.accepted
                else "被拒絕"
                if verdict.rejected
                else "沒看到明確的回報"
            ),
        )
        verdict.answers.append(
            "回報裡的原委託流水號跟送單拿到的："
            + {True: "一樣", False: "不一樣（這次是用內容認的）", None: "沒看到回報"}[
                run.seq_matched
            ]
        )
        verdict.answers.append(f"元大給的委託書號：{run.order_no or '（沒拿到）'}")
        verdict.answers.append(
            f"刪單：{'確認刪掉了' if verdict.cancelled else '沒有等到刪單的回報'}"
        )
        if verdict.rest_note:
            verdict.answers.append(verdict.rest_note)
        return verdict
    finally:
        link.logout()
        say("已登出。")


def summary(verdict: Verdict) -> list[str]:
    """最後講給人看的幾行。"""
    if not verdict.sent:
        return ["結果：沒有送出委託。"]
    lines = ["結果：", *(f"  - {answer}" for answer in verdict.answers)]
    if verdict.filled:
        lines.append("※※ 驗證用的委託成交了：你現在多了 1 口部位，請到元大 App 自己處理。")
    if verdict.may_rest:
        lines.append("※※ 那筆委託可能還掛著。請現在打開元大 App 看委託，有的話自己刪掉。")
    elif not (verdict.cancelled or verdict.rejected):
        lines.append(
            "查詢顯示沒有多出掛著的單，但沒有等到明確的回報：保險起見請打開元大 App 看一眼委託。"
        )
    elif verdict.cancelled:
        lines.append("委託已經刪掉，帳上沒有留下掛著的單。")
    elif verdict.rejected:
        lines.append("委託被拒絕，沒有進到交易所，帳上沒有留下東西。")
    return lines
