"""讀 TOML 設定並驗證。所有參數都從這裡進來，程式裡不寫死數字。"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from datetime import time
from math import isfinite
from pathlib import Path
from typing import Any

MODES = ("sim", "live")
# 真單模式一定要設的風控上限（期貨商對程式交易的要求，SPEC A-010）
LIVE_REQUIRED = (
    "daily_loss_limit_twd",
    "max_orders_per_minute",
    "max_consecutive_broker_rejects",
    "position_stop_loss_twd",
)
NOTIFY_CHANNELS = ("telegram",)
# 引擎會寫出的事件種類；每一種 notify 都有白話範本（SPEC A-006 AC3，有測試守著兩邊一致）
NOTIFY_KINDS = (
    "fill",
    "halt",
    "release",
    "stop",
    "correction",
    "link",
    "broker_reject",
    "foreign_order",
    "reject",
    "order",
    "cancel",
    "cancelled",
    "control",
    "control_link",
)
# 真單模式一定要通知的種類：成交，與所有會標「注意／要處理」的事（SPEC A-006 AC8）
NOTIFY_LIVE_REQUIRED = (
    "fill",
    "halt",
    "stop",
    "correction",
    "link",
    "broker_reject",
    "foreign_order",
    "control",
    "control_link",
)


# 通知的三級（notify.Level 的名字，小寫）
NOTIFY_LEVELS = ("info", "warn", "act")


class ConfigError(ValueError):
    """設定檔有問題。"""


@dataclass(frozen=True)
class ContractConfig:
    """商品規格與成本。"""

    symbol: str
    point_value: float  # 一點幾元
    commission_twd: float  # 每口單邊手續費
    tax_rate: float  # 期交稅率（對契約價值）


@dataclass(frozen=True)
class RiskConfig:
    """風控參數。四個可以是 None 的上限在模擬可以不設，真單一定要設（LIVE_REQUIRED）。"""

    min_position: int
    max_position: int
    max_order_qty: int
    max_entries_per_day: int
    entry_start: time
    entry_end: time
    max_quote_age_s: float
    force_flat_time: time  # 這個時間之後還有部位就由系統強制平倉
    order_timeout_s: float  # 委託送出後超過這麼久沒成交就刪單
    daily_loss_limit_twd: float | None
    max_orders_per_minute: int | None = None  # 一分鐘內最多送幾筆委託（含平倉）；到了就暫停送單
    max_consecutive_broker_rejects: int | None = None  # 連續被券商拒絕幾筆就暫停送單
    position_stop_loss_twd: float | None = None  # 單一部位未實現虧損到這個金額就由系統平倉


@dataclass(frozen=True)
class SessionConfig:
    """一般交易時段。"""

    start: time
    end: time


@dataclass(frozen=True)
class SimConfig:
    """模擬券商的成交假設。"""

    latency_s: float  # 送出後過這麼久的第一筆行情才成交
    slippage_points: float  # 市價單每邊滑價幾點


@dataclass(frozen=True)
class MomentumConfig:
    """動能順勢轉接的參數（策略本身的參數用原版預設值，不在這裡）。"""

    eval_interval_s: float  # 每隔多久評估一次訊號
    market_refresh_s: float  # 大盤 context 多久重建一次
    expected_slippage_points: float  # 送單前驗證用的預估成交價＝現價＋這個點數
    contracts: int  # 每次進場幾口


@dataclass(frozen=True)
class ControlConfig:
    """遠端緊急停止（A-011）。"""

    poll_s: float  # 多久讀一次停止指令（用時鐘，不靠行情）
    flatten_timeout_s: float  # 停止後這麼久還沒確認平掉，就回報「要人處理」
    stale_s: float  # 指令檔超過這麼久沒更新，就當成遠端停止這條路斷了


@dataclass(frozen=True)
class AgentConfig:
    """常駐的交易 agent（A-019）。"""

    arm_at_open: bool  # True＝每天一開始就運作；False＝待命，要按「啟動」。真單也可以 True（D-239）
    trader_start: time  # 每天幾點把交易的那一半開起來（開盤前）
    restart_wait_s: float  # 哪一支程序自己結束了，等幾秒重開（之後每次加倍）
    restart_wait_max_s: float  # 重開的間隔最長到幾秒
    steady_s: float  # 一支程序活過這麼久，重開的間隔就從頭算
    # 檢查今天的行情有沒有漏錄（A-024）。兩個都沒設＝不檢查
    record_late_s: float | None = (
        None  # 開盤後這麼久還沒有第一筆就算開頭漏了；也是開盤、收盤後多久做檢查
    )
    record_gap_s: float | None = None  # 盤中兩筆之間隔超過這麼久就算中間漏了
    # D-239：按過「開始」就開著到按「停止」——往前看幾天的回報；0＝每天照 arm_at_open
    carry_arm_days: int = 0


@dataclass(frozen=True)
class WatchdogConfig:
    """獨立看門程式（A-020）。"""

    check_s: float  # 多久檢查一次
    heartbeat_stale_s: float  # 交易程式的心跳超過這麼久沒更新就算出事
    tick_stale_s: float  # 盤中行情超過這麼久沒有新的就算出事
    stop_grace_s: float  # 收到遠端緊急停止後，等主程式這麼久；它沒回報就由看門程式處理
    position_check_s: float | None = (
        None  # 真單：隔多久向元大查一次部位（連續兩次一樣才比對）；真單一定要設
    )


@dataclass(frozen=True)
class YuantaConfig:
    """元大下單（A-009）。現在只有乾跑：組出委託欄位、講一行，不送出。"""

    product: str  # 元大的商品代號前三碼，例 TMF（微台）；月份由程式照日期接上
    offset: str  # 新平倉：""＝自動、"0"＝新倉、"1"＝平倉、"2"＝當沖
    market_type: str  # 市價單用哪一種：M＝市價、P＝一定範圍市價
    market_cond: str  # 市價單的委託條件：I＝IOC、F＝FOK（元大規定市價不能用 ROD）
    limit_cond: str  # 限價單的委託條件：R＝ROD、I＝IOC、F＝FOK
    dry_run: bool  # true＝只講「會怎麼送」，不送出（模擬）；false＝真的送出，只能用在真單設定檔
    # 市價單改用限價送：掛在最新成交價往不利方向這麼多點（買進加、賣出減），條件照 market_cond。
    # 0＝照 market_type 送。2026-12-07：元大把價格 0 的一定範圍市價單退回「價格輸入錯誤」
    market_limit_points: float = 0.0
    # 剛成交時元大的未平倉查詢會晚一點才更新：這段時間內查到的跟自己算的不一樣就再查，最多等這麼久（0＝不等）
    position_settle_s: float = 0.0
    position_settle_step_s: float = 1.0  # 等的時候隔多久再查一次
    # 只會減少部位的委託用哪一種新平倉：None＝跟 offset 一樣；"1"＝平倉（沒有部位可平元大就退回）
    close_offset: str | None = None


YUANTA_OFFSETS = ("", "0", "1", "2")
YUANTA_MARKET_TYPES = ("M", "P")
YUANTA_MARKET_CONDS = ("I", "F")
YUANTA_LIMIT_CONDS = ("R", "I", "F")
DAILY_PRICE_LIMIT = 0.10  # 期交所：臺指類期貨每日漲跌幅上限 10%（超過的委託會被退回）


@dataclass(frozen=True)
class AccountConfig:
    """元大帳戶的餘額（A-026）：定時登入查權益數與未平倉。只查詢，不下單。"""

    host: str  # 元大下單主機
    port: str  # 連接埠（元件要字串）
    every_s: float  # 多久查一次
    logon_timeout_s: float  # 登入最多等幾秒
    wait_s: float  # 每一個查詢最多等幾秒
    account: str | None = None  # 期貨帳號不只一個時，用哪一個（末幾碼）


@dataclass(frozen=True)
class YuantaQuoteConfig:
    """元大國內行情（A-008、D-236）：登入行情主機、訂閱近月、做成逐筆檔。只收行情。"""

    host: str  # 行情主機
    day_port: str  # 日盤的埠
    day_req_type: int  # 日盤的盤別代號（元件的參數）
    night_port: str  # 夜盤的埠
    night_req_type: int  # 夜盤的盤別代號
    day_start: time  # 日盤從幾點開始連（比開盤早一點）
    day_end: time  # 日盤連到幾點（比收盤晚一點）
    night_start: time  # 夜盤從幾點開始連
    night_end: time  # 夜盤連到隔天幾點
    logon_timeout_s: float  # 登入最多等幾秒
    stale_s: float  # 盤中這麼久沒有任何報價就當成斷線，結束讓 agent 重開
    poll_s: float  # 等報價時最多等多久就回頭檢查一次
    # 登入被拒絕（例如「超過登入上限」）之後等多久才結束讓 agent 重開；0＝馬上結束。
    # 2026-12-05：每分鐘重登一次，一天被拒絕 245 次
    logon_retry_wait_s: float = 0.0


@dataclass(frozen=True)
class YuantaVerifyConfig:
    """元大驗證指令（A-009 第二段、D-233）：在正式帳戶掛 1 口很遠的買進限價單、收回報、刪掉。"""

    host: str  # 元大下單主機
    port: str  # 連接埠（元件要字串）
    far_pct: float  # 買進限價比最新成交價低多少（0.05＝5%）
    min_far_pct: float  # 送出前再看一次行情：限價離最新成交價不到這麼遠就不送
    fresh_s: float  # 富邦錄的最後一筆行情比這個舊就不送（沒有新的參考價）
    price_tick: float  # 委託價的最小跳動點（微台 1 點）
    logon_timeout_s: float  # 登入最多等幾秒
    wait_s: float  # 之後每一步（回報、查詢）最多等幾秒


@dataclass(frozen=True)
class ExportConfig:
    """給網站的狀態輸出。"""

    max_events: int  # 今日大事最多留幾則（留最新的）


@dataclass(frozen=True)
class NotifyConfig:
    """手機通知。金鑰與收件對象不在這裡，只從環境變數讀。"""

    channel: str  # 送到哪（NOTIFY_CHANNELS）
    name: str  # 通知裡怎麼稱呼這個商品
    kinds: tuple[str, ...]  # 要通知哪些種類的事（NOTIFY_KINDS）
    quiet_routine: bool  # 一般通知（成交、解除、連線恢復）靜音送達；「注意」「要處理」一定會響
    throttle_s: float  # 同一件事多久內不重複通知（超過的合併成一則）
    burst: int  # 同一類通知在 throttle_s 內最多即時送幾則
    timeout_s: float  # 送一次最多等幾秒
    warn_after_attempts: int  # 一則通知連續失敗幾次就留一筆紀錄（之後還是繼續試）
    retry_wait_s: float  # 每次重試前等幾秒
    queue_size: int  # 還沒送出的通知最多排幾則；滿了新的會被丟掉並留紀錄
    close_wait_s: float  # 程式結束時最多等幾秒把還沒送的送完


@dataclass(frozen=True)
class NotifyPushConfig:
    """第二管道：網站 App（PWA）的推播。私密金鑰不在這裡，只從環境變數讀。"""

    min_level: str  # 這一級以上才送（NOTIFY_LEVELS）
    url: str  # 點通知打開哪裡
    ttl_s: int  # 手機關機時推播服務最多替我們留幾秒
    timeout_s: float  # 送一次最多等幾秒
    allowed_hosts: tuple[str, ...]  # 只接受這些推播服務（本身或子網域）
    subject: str  # 推播服務出問題時聯絡誰（https: 或 mailto:）


@dataclass(frozen=True)
class Config:
    """整份設定。"""

    mode: str
    contract: ContractConfig
    risk: RiskConfig
    session: SessionConfig
    sim: SimConfig
    momentum: MomentumConfig | None = None
    export: ExportConfig | None = None
    control: ControlConfig | None = None
    notify: NotifyConfig | None = None
    notify_push: NotifyPushConfig | None = None
    agent: AgentConfig | None = None
    watchdog: WatchdogConfig | None = None
    yuanta: YuantaConfig | None = None
    yuanta_verify: YuantaVerifyConfig | None = None
    account: AccountConfig | None = None
    yuanta_quote: YuantaQuoteConfig | None = None


def _need(table: dict[str, Any], key: str, where: str) -> Any:
    if key not in table:
        raise ConfigError(f"設定缺 [{where}] {key}")
    return table[key]


def _clock(text: Any, where: str) -> time:
    if not isinstance(text, str):
        raise ConfigError(f'{where} 要是 "HH:MM:SS" 字串，拿到 {text!r}')
    try:
        return time.fromisoformat(text)
    except ValueError as exc:
        raise ConfigError(f"{where} 不是合法時間：{text!r}") from exc


def _amount(
    table: dict[str, Any], key: str, where: str, *, whole: bool = False, zero_ok: bool = False
) -> float:
    """讀一個有限、不是負的數字（zero_ok 為 False 時還要大於 0；whole 時要是整數）。"""
    value = _need(table, key, where)
    ok = isinstance(value, int | float) and not isinstance(value, bool) and isfinite(value)
    if not ok or (whole and value != int(value)):
        kind = "整數" if whole else "數字"
        raise ConfigError(f"[{where}] {key} 要是有限的{kind}，拿到 {value!r}")
    if value < 0 or (value == 0 and not zero_ok):
        limit = "不能是負的" if zero_ok else "要大於 0"
        raise ConfigError(f"[{where}] {key} {limit}：{value!r}")
    return float(value)


def _parse_notify_push(n: dict[str, Any]) -> NotifyPushConfig:
    level = _need(n, "min_level", "notify_push")
    if level not in NOTIFY_LEVELS:
        raise ConfigError(f"[notify_push] min_level 要是 {NOTIFY_LEVELS} 其中之一，拿到 {level!r}")
    url = _need(n, "url", "notify_push")
    if not isinstance(url, str) or not url.startswith("https://"):
        raise ConfigError(f"[notify_push] url 要是 https:// 開頭的網址，拿到 {url!r}")
    hosts = _need(n, "allowed_hosts", "notify_push")
    if not isinstance(hosts, list) or not hosts or not all(isinstance(h, str) and h for h in hosts):
        raise ConfigError(f"[notify_push] allowed_hosts 要是一串推播服務的主機名稱，拿到 {hosts!r}")
    subject = _need(n, "subject", "notify_push")
    if not isinstance(subject, str) or not subject.startswith(("https://", "mailto:")):
        raise ConfigError(f"[notify_push] subject 要是 https: 或 mailto: 開頭，拿到 {subject!r}")
    return NotifyPushConfig(
        min_level=level,
        url=url,
        ttl_s=int(_amount(n, "ttl_s", "notify_push", whole=True)),
        timeout_s=_amount(n, "timeout_s", "notify_push"),
        allowed_hosts=tuple(hosts),
        subject=subject,
    )


def _parse_notify(n: dict[str, Any]) -> NotifyConfig:
    kinds = _need(n, "kinds", "notify")
    if not isinstance(kinds, list) or not kinds or not all(isinstance(k, str) for k in kinds):
        raise ConfigError(f"[notify] kinds 要是一串種類名稱（至少一個），拿到 {kinds!r}")
    unknown = sorted(set(kinds) - set(NOTIFY_KINDS))
    if unknown:
        raise ConfigError(f"[notify] kinds 有不認得的種類 {unknown}（可用：{NOTIFY_KINDS}）")
    if len(set(kinds)) != len(kinds):
        raise ConfigError(f"[notify] kinds 有重複的種類：{kinds}")
    quiet = _need(n, "quiet_routine", "notify")
    if not isinstance(quiet, bool):
        raise ConfigError(f"[notify] quiet_routine 要是 true 或 false，拿到 {quiet!r}")

    def number(key: str, *, whole: bool = False, zero_ok: bool = False) -> float:
        return _amount(n, key, "notify", whole=whole, zero_ok=zero_ok)

    notify = NotifyConfig(
        channel=str(_need(n, "channel", "notify")),
        name=str(_need(n, "name", "notify")).strip(),
        kinds=tuple(kinds),
        quiet_routine=quiet,
        throttle_s=number("throttle_s"),
        burst=int(number("burst", whole=True)),
        timeout_s=number("timeout_s"),
        warn_after_attempts=int(number("warn_after_attempts", whole=True)),
        retry_wait_s=number("retry_wait_s"),  # 0 會讓送不出去時不停地重試，佔住處理器
        queue_size=int(number("queue_size", whole=True)),
        close_wait_s=number("close_wait_s", zero_ok=True),
    )
    if notify.channel not in NOTIFY_CHANNELS:
        raise ConfigError(
            f"[notify] channel 要是 {NOTIFY_CHANNELS} 其中之一，拿到 {notify.channel!r}"
        )
    if not notify.name:
        raise ConfigError("[notify] name 不能是空的（通知裡怎麼稱呼這個商品）")
    return notify


def _carry_days(agent: dict[str, Any]) -> int:
    """[agent] carry_arm_days：沒寫＝0（不記）。"""
    days = agent.get("carry_arm_days", 0)
    if isinstance(days, bool) or not isinstance(days, int) or days < 0:
        raise ConfigError(f"[agent] carry_arm_days 要是 0 以上的整數：{days!r}")
    return days


def parse_config(raw: dict[str, Any]) -> Config:
    """把 TOML 讀出來的 dict 轉成 Config，順便驗證。"""
    mode = _need(raw, "mode", "根")
    if mode not in MODES:
        raise ConfigError(f"mode 要是 {MODES} 其中之一，拿到 {mode!r}")
    c = _need(raw, "contract", "根")
    r = _need(raw, "risk", "根")
    se = _need(raw, "session", "根")
    si = _need(raw, "sim", "根")
    contract = ContractConfig(
        symbol=str(_need(c, "symbol", "contract")),
        point_value=float(_need(c, "point_value", "contract")),
        commission_twd=float(_need(c, "commission_twd", "contract")),
        tax_rate=float(_need(c, "tax_rate", "contract")),
    )
    limit = r.get("daily_loss_limit_twd")
    rate = r.get("max_orders_per_minute")
    rejects = r.get("max_consecutive_broker_rejects")
    stop = r.get("position_stop_loss_twd")
    risk = RiskConfig(
        min_position=int(_need(r, "min_position", "risk")),
        max_position=int(_need(r, "max_position", "risk")),
        max_order_qty=int(_need(r, "max_order_qty", "risk")),
        max_entries_per_day=int(_need(r, "max_entries_per_day", "risk")),
        entry_start=_clock(_need(r, "entry_start", "risk"), "risk.entry_start"),
        entry_end=_clock(_need(r, "entry_end", "risk"), "risk.entry_end"),
        max_quote_age_s=float(_need(r, "max_quote_age_s", "risk")),
        force_flat_time=_clock(_need(r, "force_flat_time", "risk"), "risk.force_flat_time"),
        order_timeout_s=float(_need(r, "order_timeout_s", "risk")),
        daily_loss_limit_twd=None if limit is None else float(limit),
        max_orders_per_minute=None if rate is None else int(rate),
        max_consecutive_broker_rejects=None if rejects is None else int(rejects),
        position_stop_loss_twd=None if stop is None else float(stop),
    )
    session = SessionConfig(
        start=_clock(_need(se, "start", "session"), "session.start"),
        end=_clock(_need(se, "end", "session"), "session.end"),
    )
    sim = SimConfig(
        latency_s=float(_need(si, "latency_s", "sim")),
        slippage_points=float(_need(si, "slippage_points", "sim")),
    )
    if session.start >= session.end:
        raise ConfigError(f"交易時段起點要早於終點：{session.start} ~ {session.end}")
    if sim.latency_s < 0 or sim.slippage_points < 0:
        raise ConfigError(f"sim 的延遲與滑價不能是負的：{sim}")
    if risk.order_timeout_s <= 0:
        raise ConfigError(f"risk.order_timeout_s 要大於 0：{risk.order_timeout_s}")
    if not risk.entry_end <= risk.force_flat_time <= session.end:
        raise ConfigError(
            f"強制平倉時間要在進場終點與收盤之間：{risk.entry_end} ≤ {risk.force_flat_time} ≤ {session.end}"
        )
    if contract.point_value <= 0 or contract.commission_twd < 0 or contract.tax_rate < 0:
        raise ConfigError(f"contract 的數值不合理：{contract}")
    if not risk.min_position <= 0 <= risk.max_position:
        raise ConfigError(f"部位上下限要包含 0：min={risk.min_position} max={risk.max_position}")
    if risk.max_order_qty <= 0 or risk.max_entries_per_day <= 0 or risk.max_quote_age_s <= 0:
        raise ConfigError(f"risk 的上限要大於 0：{risk}")
    if risk.entry_start >= risk.entry_end:
        raise ConfigError(f"進場時段起點要早於終點：{risk.entry_start} ~ {risk.entry_end}")
    if risk.daily_loss_limit_twd is not None and risk.daily_loss_limit_twd <= 0:
        raise ConfigError(f"每日虧損上限要是正數（元）：{risk.daily_loss_limit_twd}")
    for key in LIVE_REQUIRED[1:]:
        value = getattr(risk, key)
        if value is not None and value <= 0:
            raise ConfigError(f"[risk] {key} 要大於 0：{value}")
    for key in LIVE_REQUIRED:
        if mode == "live" and getattr(risk, key) is None:
            raise ConfigError(f'真單模式（mode = "live"）一定要設 [risk] {key}')
    momentum = None
    if "momentum" in raw:
        m = raw["momentum"]
        momentum = MomentumConfig(
            eval_interval_s=float(_need(m, "eval_interval_s", "momentum")),
            market_refresh_s=float(_need(m, "market_refresh_s", "momentum")),
            expected_slippage_points=float(_need(m, "expected_slippage_points", "momentum")),
            contracts=int(_need(m, "contracts", "momentum")),
        )
        if momentum.eval_interval_s <= 0 or momentum.market_refresh_s <= 0:
            raise ConfigError(f"momentum 的間隔要大於 0：{momentum}")
        if momentum.expected_slippage_points < 0:
            raise ConfigError(f"momentum.expected_slippage_points 不能是負的：{momentum}")
        if not 0 < momentum.contracts <= risk.max_order_qty:
            raise ConfigError(
                f"momentum.contracts={momentum.contracts} 要在 1～risk.max_order_qty={risk.max_order_qty}"
            )
    export = None
    if "export" in raw:
        export = ExportConfig(max_events=int(_need(raw["export"], "max_events", "export")))
        if export.max_events <= 0:
            raise ConfigError(f"[export] max_events 要大於 0：{export.max_events}")
    notify = _parse_notify(raw["notify"]) if "notify" in raw else None
    notify_push = _parse_notify_push(raw["notify_push"]) if "notify_push" in raw else None
    if notify_push is not None and notify is None:
        raise ConfigError("[notify_push] 是第二個管道，要先有 [notify]（Telegram）才能開")
    if mode == "live":
        # D-223：通知沒做完不上真單；做完之後，真單沒開通知就拒絕啟動（D-224）
        if notify is None:
            raise ConfigError('真單模式（mode = "live"）一定要有 [notify]：成交與異常要通知手機')
        missing = [k for k in NOTIFY_LIVE_REQUIRED if k not in notify.kinds]
        if missing:
            raise ConfigError(f"真單模式的 [notify] kinds 少了一定要通知的種類：{missing}")
    control = None
    if "control" in raw:
        c2 = raw["control"]
        control = ControlConfig(
            poll_s=float(_need(c2, "poll_s", "control")),
            flatten_timeout_s=float(_need(c2, "flatten_timeout_s", "control")),
            stale_s=float(_need(c2, "stale_s", "control")),
        )
        if control.poll_s <= 0 or control.flatten_timeout_s <= 0:
            raise ConfigError(f"[control] poll_s 與 flatten_timeout_s 要大於 0：{control}")
        if control.stale_s < 2 * control.poll_s:
            raise ConfigError(
                f"[control] stale_s 至少要是 poll_s 的兩倍（不然正常的延遲也會被當成斷線）：{control}"
            )
    if mode == "live" and control is None:
        raise ConfigError('真單模式（mode = "live"）一定要設 [control]（遠端緊急停止，D-225）')
    agent = None
    if "agent" in raw:
        a = raw["agent"]
        arm = _need(a, "arm_at_open", "agent")
        if not isinstance(arm, bool):
            raise ConfigError(f"[agent] arm_at_open 要是 true 或 false：{arm!r}")
        agent = AgentConfig(
            arm_at_open=arm,
            carry_arm_days=_carry_days(a),
            trader_start=_clock(_need(a, "trader_start", "agent"), "agent.trader_start"),
            restart_wait_s=float(_need(a, "restart_wait_s", "agent")),
            restart_wait_max_s=float(_need(a, "restart_wait_max_s", "agent")),
            steady_s=float(_need(a, "steady_s", "agent")),
            record_late_s=None if a.get("record_late_s") is None else float(a["record_late_s"]),
            record_gap_s=None if a.get("record_gap_s") is None else float(a["record_gap_s"]),
        )
        if (agent.record_late_s is None) != (agent.record_gap_s is None):
            raise ConfigError(
                "[agent] record_late_s 與 record_gap_s 要一起設（或都不設＝不檢查漏錄）"
            )
        if any(v is not None and v <= 0 for v in (agent.record_late_s, agent.record_gap_s)):
            raise ConfigError(f"[agent] record_late_s、record_gap_s 要大於 0：{agent}")
        if agent.trader_start >= session.start:
            raise ConfigError(
                f"[agent] trader_start={agent.trader_start} 要早於開盤 {session.start}"
            )
        if not 0 < agent.restart_wait_s <= agent.restart_wait_max_s or agent.steady_s <= 0:
            raise ConfigError(f"[agent] 重開的秒數不對（要大於 0，而且最長不能比起始短）：{agent}")
    watchdog = None
    if "watchdog" in raw:
        w = raw["watchdog"]
        watchdog = WatchdogConfig(
            check_s=float(_need(w, "check_s", "watchdog")),
            heartbeat_stale_s=float(_need(w, "heartbeat_stale_s", "watchdog")),
            tick_stale_s=float(_need(w, "tick_stale_s", "watchdog")),
            stop_grace_s=float(_need(w, "stop_grace_s", "watchdog")),
            position_check_s=None
            if w.get("position_check_s") is None
            else float(w["position_check_s"]),
        )
        if watchdog.position_check_s is not None and watchdog.position_check_s <= 0:
            raise ConfigError(f"[watchdog] position_check_s 要大於 0：{watchdog.position_check_s}")
        if min(watchdog.check_s, watchdog.tick_stale_s, watchdog.stop_grace_s) <= 0:
            raise ConfigError(f"[watchdog] 的秒數都要大於 0：{watchdog}")
        # 沒有 [control] 的設定檔照樣讀得進來（重播用不到看門程式）；要跑看門程式時才檢查兩段都在
        if control is not None and watchdog.heartbeat_stale_s < 2 * control.poll_s:
            raise ConfigError(
                "[watchdog] heartbeat_stale_s 至少要是 [control] poll_s 的兩倍"
                f"（不然正常的間隔也會被當成沒心跳）：{watchdog}"
            )
    yuanta = None
    if "yuanta" in raw:
        y = raw["yuanta"]
        dry_run = _need(y, "dry_run", "yuanta")
        if not isinstance(dry_run, bool):
            raise ConfigError(f"[yuanta] dry_run 要是 true 或 false：{dry_run!r}")
        yuanta = YuantaConfig(
            product=str(_need(y, "product", "yuanta")),
            offset=str(_need(y, "offset", "yuanta")),
            market_type=str(_need(y, "market_type", "yuanta")),
            market_cond=str(_need(y, "market_cond", "yuanta")),
            limit_cond=str(_need(y, "limit_cond", "yuanta")),
            dry_run=dry_run,
            market_limit_points=float(y.get("market_limit_points", 0.0)),
            position_settle_s=float(y.get("position_settle_s", 0.0)),
            position_settle_step_s=float(y.get("position_settle_step_s", 1.0)),
            close_offset=None if y.get("close_offset") is None else str(y["close_offset"]),
        )
        if yuanta.market_limit_points < 0:
            raise ConfigError(f"[yuanta] market_limit_points 不能是負的：{yuanta}")
        if yuanta.close_offset is not None and yuanta.close_offset not in YUANTA_OFFSETS:
            raise ConfigError(
                f"[yuanta] close_offset 要是 {YUANTA_OFFSETS} 其中之一，拿到 {yuanta.close_offset!r}"
            )
        if yuanta.position_settle_s < 0 or yuanta.position_settle_step_s <= 0:
            raise ConfigError(
                f"[yuanta] position_settle_s 不能是負的、position_settle_step_s 要大於 0：{yuanta}"
            )
        for name, value, allowed in (
            ("offset", yuanta.offset, YUANTA_OFFSETS),
            ("market_type", yuanta.market_type, YUANTA_MARKET_TYPES),
            ("market_cond", yuanta.market_cond, YUANTA_MARKET_CONDS),
            ("limit_cond", yuanta.limit_cond, YUANTA_LIMIT_CONDS),
        ):
            if value not in allowed:
                raise ConfigError(f"[yuanta] {name} 要是 {allowed} 其中之一，拿到 {value!r}")
        if not yuanta.product.isalnum():
            raise ConfigError(f"[yuanta] product 要是商品代號（英數字），拿到 {yuanta.product!r}")
        # 真的送出只放在真單設定檔；要不要用真單設定檔，由使用者在桌面程式的「真單送出」開關決定（D-238）
        if not yuanta.dry_run and mode != "live":
            raise ConfigError(
                '[yuanta] dry_run = false 只能用在真單設定檔（mode = "live"）；模擬設定檔要是 true'
            )
    yuanta_verify = None
    if "yuanta_verify" in raw:
        v = raw["yuanta_verify"]
        where = "yuanta_verify"
        yuanta_verify = YuantaVerifyConfig(
            host=str(_need(v, "host", where)),
            port=str(_need(v, "port", where)),
            far_pct=float(_need(v, "far_pct", where)),
            min_far_pct=float(_need(v, "min_far_pct", where)),
            fresh_s=float(_need(v, "fresh_s", where)),
            price_tick=float(_need(v, "price_tick", where)),
            logon_timeout_s=float(_need(v, "logon_timeout_s", where)),
            wait_s=float(_need(v, "wait_s", where)),
        )
        if not yuanta_verify.host or not yuanta_verify.port.isdigit():
            raise ConfigError(f"[yuanta_verify] host 要有、port 要是數字：{yuanta_verify}")
        if not 0 < yuanta_verify.min_far_pct <= yuanta_verify.far_pct < DAILY_PRICE_LIMIT:
            raise ConfigError(
                "[yuanta_verify] 要 0 < min_far_pct ≤ far_pct < "
                f"{DAILY_PRICE_LIMIT}（每日漲跌幅上限，再遠會被交易所退回）：{yuanta_verify}"
            )
        seconds = (yuanta_verify.fresh_s, yuanta_verify.logon_timeout_s, yuanta_verify.wait_s)
        if min(*seconds, yuanta_verify.price_tick) <= 0:
            raise ConfigError(f"[yuanta_verify] 的秒數與 price_tick 都要大於 0：{yuanta_verify}")
    account = None
    if "account" in raw:
        a, where = raw["account"], "account"
        suffix = a.get("account")
        account = AccountConfig(
            host=str(_need(a, "host", where)),
            port=str(_need(a, "port", where)),
            every_s=float(_need(a, "every_s", where)),
            logon_timeout_s=float(_need(a, "logon_timeout_s", where)),
            wait_s=float(_need(a, "wait_s", where)),
            account=None if suffix is None else str(suffix),
        )
        if not account.host or not account.port.isdigit():
            raise ConfigError(f"[account] host 要有、port 要是數字：{account}")
        if min(account.logon_timeout_s, account.wait_s) <= 0:
            raise ConfigError(f"[account] 的秒數都要大於 0：{account}")
        if account.every_s < account.logon_timeout_s + 2 * account.wait_s:
            raise ConfigError(
                "[account] every_s 要比一輪最久的時間（登入＋兩個查詢）長，"
                f"不然上一輪還沒做完就要開始下一輪：{account}"
            )
        if account.account is not None and not account.account.isdigit():
            raise ConfigError(f"[account] account 要是帳號的末幾碼（數字）：{account.account!r}")
    yuanta_quote = None
    if "yuanta_quote" in raw:
        q, where = raw["yuanta_quote"], "yuanta_quote"
        yuanta_quote = YuantaQuoteConfig(
            host=str(_need(q, "host", where)),
            day_port=str(_need(q, "day_port", where)),
            day_req_type=int(_need(q, "day_req_type", where)),
            night_port=str(_need(q, "night_port", where)),
            night_req_type=int(_need(q, "night_req_type", where)),
            day_start=_clock(_need(q, "day_start", where), "[yuanta_quote] day_start"),
            day_end=_clock(_need(q, "day_end", where), "[yuanta_quote] day_end"),
            night_start=_clock(_need(q, "night_start", where), "[yuanta_quote] night_start"),
            night_end=_clock(_need(q, "night_end", where), "[yuanta_quote] night_end"),
            logon_timeout_s=float(_need(q, "logon_timeout_s", where)),
            stale_s=float(_need(q, "stale_s", where)),
            poll_s=float(_need(q, "poll_s", where)),
            logon_retry_wait_s=float(q.get("logon_retry_wait_s", 0.0)),
        )
        if yuanta_quote.logon_retry_wait_s < 0:
            raise ConfigError(f"[yuanta_quote] logon_retry_wait_s 不能是負的：{yuanta_quote}")
        if not (yuanta_quote.day_port.isdigit() and yuanta_quote.night_port.isdigit()):
            raise ConfigError(f"[yuanta_quote] 的埠要是數字：{yuanta_quote}")
        if min(yuanta_quote.logon_timeout_s, yuanta_quote.stale_s, yuanta_quote.poll_s) <= 0:
            raise ConfigError(f"[yuanta_quote] 的秒數都要大於 0：{yuanta_quote}")
        if not (
            yuanta_quote.night_end
            < yuanta_quote.day_start
            < yuanta_quote.day_end
            < yuanta_quote.night_start
        ):
            raise ConfigError(
                "[yuanta_quote] 時間要照 night_end < day_start < day_end < night_start 排"
                f"（夜盤跨過半夜）：{yuanta_quote}"
            )
    return Config(
        mode=mode,
        contract=contract,
        risk=risk,
        session=session,
        sim=sim,
        momentum=momentum,
        export=export,
        control=control,
        notify=notify,
        notify_push=notify_push,
        agent=agent,
        watchdog=watchdog,
        yuanta=yuanta,
        yuanta_verify=yuanta_verify,
        account=account,
        yuanta_quote=yuanta_quote,
    )


def load_config(path: Path) -> Config:
    """讀一份 TOML 設定檔。"""
    with path.open("rb") as fh:
        return parse_config(tomllib.load(fh))
