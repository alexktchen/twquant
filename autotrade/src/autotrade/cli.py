"""指令列：檢查設定、用期交所逐筆重播一天、把狀態寫成檔案給網站、通知手機、跑跟雲端溝通的中繼程式。"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time as time_module
import tomllib
from collections.abc import Callable, Sequence
from datetime import date, datetime, timedelta
from pathlib import Path

from autotrade.account_loop import AccountWatch
from autotrade.account_loop import run as run_account_loop
from autotrade.agent import WATCHDOG_DIR, AgentSetup, Supervisor, day_plan
from autotrade.agent import run as run_supervisor
from autotrade.bell import PgBell, open_bell
from autotrade.broker.base import Broker
from autotrade.broker.sim import SimBroker
from autotrade.broker.yuanta import YuantaFormatError
from autotrade.broker.yuanta_link import YuantaLinkError, open_link
from autotrade.broker.yuanta_live import LinkWatch, YuantaBroker, YuantaWatchBroker
from autotrade.config import Config, ConfigError, load_config
from autotrade.control import FileControl
from autotrade.delivery import (
    ENV_CHAT,
    ENV_TOKEN,
    ENV_VAPID,
    Failure,
    Outbox,
    Outgoing,
    PrintSender,
    PushPost,
    Sender,
    SendError,
    WebPushSender,
    parse_push_subscriptions,
    push_senders,
    pywebpush_post,
    telegram_from_env,
    telegram_tell_chat_ids,
)
from autotrade.drill import Drill, drill_config, load_prices
from autotrade.engine import Engine, Event
from autotrade.export import dumps, env_value, snapshot
from autotrade.feed.follow import FollowFile, PacedTicks, TickSource
from autotrade.feed.recorded import read_recorded_day
from autotrade.feed.replay import read_taifex_day
from autotrade.jobs import TICKS_NAME
from autotrade.journal import Journal, read_journal
from autotrade.model import TAIPEI, front_month_code
from autotrade.notify import Channel, Level, Message, Notifier, Report, sample, where_of
from autotrade.relay import RELAY_NAMES, Relay, open_pg, run
from autotrade.runner import Runner, paced_clock, wall_clock
from autotrade.strategy.base import NullStrategy, Strategy
from autotrade.strategy.momentum import MomentumStrategy, load_original
from autotrade.tickrelay import RecordCheck, TickRelay, fubon_symbol, open_tick_db
from autotrade.tickrelay import run as run_tick_relay
from autotrade.watchdog import Alert, SimWatchBroker, WatchBroker, Watchdog
from autotrade.yuanta_verify import (
    ENV_ID,
    ENV_PASSWORD,
    VerifyRefused,
    last_trade,
    pick_account,
    run_verify,
    summary,
)

STRATEGIES = ("none", "momentum")
FEEDS = ("taifex", "recorded")
NOTIFY_MODES = ("print", "send")  # print＝印在畫面上（不連網）；send＝真的送到手機
PUSH_LABEL = "網站推播"


def build_strategy(name: str, cfg: Config, ms_repo: Path | None) -> Strategy:
    """依名稱建立策略。momentum 需要網友原版程式的資料夾。"""
    if name == "none":
        return NullStrategy()
    if name == "momentum":
        if ms_repo is None:
            raise ValueError(
                "--strategy momentum 要給 --ms-repo（網友原版 Momentum_Scalping 的資料夾）"
            )
        if cfg.momentum is None:
            raise ValueError("設定檔沒有 [momentum]")
        mods, params = load_original(ms_repo)
        return MomentumStrategy(mods, params, cfg.momentum, cfg.contract)
    raise ValueError(f"不認得的策略：{name!r}（可用：{STRATEGIES}）")


def read_env(names: Sequence[str], env_file: Path | None) -> dict[str, str]:
    """讀指定名稱的環境變數；環境裡沒有就從 env_file 找同名的變數。只讀這幾個，不印出來。"""
    text = env_file.read_text(encoding="utf-8") if env_file is not None else ""
    found: dict[str, str] = {}
    for name in names:
        value = os.environ.get(name) or env_value(text, name)
        if value:
            found[name] = value
    return found


def failure_writer(path: Path | None, channel: str = "Telegram") -> Callable[[Failure], None]:
    """沒送出去的通知：印到 stderr；有給檔案就再記一列 JSON（只增不改）。channel＝哪個管道。"""

    def write(failure: Failure) -> None:
        state = "沒送出去" if failure.final else "還在重試"
        print(f"通知{state}（{channel}）：{failure.title}（{failure.reason}）", file=sys.stderr)
        if path is not None:
            row = {
                "channel": channel,
                "ts": failure.ts.isoformat(),
                "title": failure.title,
                "reason": failure.reason,
                "attempts": failure.attempts,
                "final": failure.final,
            }
            with path.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")

    return write


def load_push_senders(cfg: Config, push_subs: Path, env_file: Path | None) -> list[WebPushSender]:
    """讀本機的推播訂閱檔，每台裝置一個送出端（用網站的 VAPID 私密金鑰）。"""
    if cfg.notify_push is None:
        raise ConfigError("設定檔沒有 [notify_push]，不能送網站推播")
    subs = parse_push_subscriptions(
        push_subs.read_text(encoding="utf-8"), cfg.notify_push.allowed_hosts
    )
    return push_senders(read_env((ENV_VAPID,), env_file), cfg.notify_push, subs, push_factory)


def push_factory(key: str, subject: str) -> PushPost:
    """真的送網站推播的方式（測試會換掉 pywebpush_post）。"""
    return pywebpush_post(key, subject)


def open_notifier(
    cfg: Config,
    mode: str,
    env_file: Path | None,
    notify_log: Path | None,
    push_subs: Path | None = None,
    *,
    replay: bool = True,
) -> Notifier:
    """建立通知：print 印在畫面上，send 用 .env 的金鑰真的送；給 push_subs 再加網站推播。背景執行緒在這裡開。

    replay＝這是不是重播／回放（通知開頭會標出來）；盤中的交易程式傳 False。
    """
    if cfg.notify is None:
        raise ConfigError("設定檔沒有 [notify]，不能開通知")
    if mode not in NOTIFY_MODES:
        raise ValueError(f"不認得的通知方式：{mode!r}（可用：{NOTIFY_MODES}）")
    if push_subs is not None and mode != "send":
        raise ValueError("--push-subs 只能配 --notify send（網站推播沒有印在畫面上的模式）")
    sender: Sender = (
        PrintSender()
        if mode == "print"
        else telegram_from_env(read_env((ENV_TOKEN, ENV_CHAT), env_file), cfg.notify)
    )
    extra: list[Channel] = []
    if push_subs is not None:
        devices = load_push_senders(cfg, push_subs, env_file)  # 沒有 [notify_push] 會在這裡 raise
        assert cfg.notify_push is not None
        level = Level[cfg.notify_push.min_level.upper()]
        for device in devices:
            name = f"{PUSH_LABEL} {device.host}"
            box = Outbox.from_config(
                device, cfg.notify, on_failure=failure_writer(notify_log, name)
            )
            extra.append(Channel(name, box, level))
    outbox = Outbox.from_config(sender, cfg.notify, on_failure=failure_writer(notify_log))
    outbox.start()
    for ch in extra:
        ch.outbox.start()
    return Notifier(cfg, outbox, replay=replay, extra=extra)


def fan_out(sinks: Sequence[Callable[[Event], None]]) -> Callable[[Event], None] | None:
    """把引擎事件依序交給每個接收端；一個都沒有就回 None。"""
    if not sinks:
        return None

    def deliver(event: Event) -> None:
        for sink in sinks:
            sink(event)

    return deliver


def run_replay(
    config: Path,
    ticks: Path,
    day: date,
    strategy: str,
    journal: Path | None = None,
    ms_repo: Path | None = None,
    status_out: Path | None = None,
    notify: str | None = None,
    env_file: Path | None = None,
    notify_log: Path | None = None,
    push_subs: Path | None = None,
    feed: str = "taifex",
) -> dict[str, float | int | str]:
    """用模擬券商重播一天，回傳當日摘要。

    給 journal 就寫事件日誌，給 status_out 就寫給網站的狀態檔，給 notify 就把那天的通知印出來或送出去。
    """
    cfg = load_config(config)
    if feed == "recorded":
        # 富邦即時錄下來的逐筆（含買賣價，A-013）；檔案只有一個合約，不用挑月份
        contract, rows = (
            "recorded",
            read_recorded_day(ticks, day, cfg.session.start, cfg.session.end),
        )
    elif feed == "taifex":
        contract, rows = read_taifex_day(
            ticks, cfg.contract.symbol, day, cfg.session.start, cfg.session.end
        )
    else:
        raise ValueError(f"不認得的行情來源：{feed!r}（可用：{FEEDS}）")
    if push_subs is not None and notify is None:
        raise ValueError("--push-subs 要配 --notify send")
    notifier = (
        open_notifier(cfg, notify, env_file, notify_log, push_subs) if notify is not None else None
    )
    log: Journal | None = None
    report: Report | None = None
    try:
        log = Journal(journal) if journal is not None else None
        sinks: list[Callable[[Event], None]] = []
        if log is not None:
            sinks.append(log.write)  # 日誌先寫，通知在後
        if notifier is not None:
            sinks.append(notifier.on_event)
        engine = Engine(
            cfg, build_strategy(strategy, cfg, ms_repo), SimBroker(cfg.sim), sink=fan_out(sinks)
        )
        for tick in rows:
            engine.on_tick(tick)
            if notifier is not None:
                notifier.poll(tick.ts)
        summary = engine.finish()
    finally:
        if log is not None:
            log.close()
        if notifier is not None:
            report = notifier.close()
    if status_out is not None:
        last = engine.last_tick
        if last is None:
            raise ValueError(f"{day} 沒有行情，寫不出狀態檔")
        snap = snapshot(engine, last.ts, source="replay", status="closed", strategy=strategy)
        write_text_atomic(status_out, dumps(snap))
    result: dict[str, float | int | str] = {
        "day": day.isoformat(),
        "contract": contract,
        "ticks": len(rows),
        **summary,
    }
    if report is not None:
        result |= {"notify_sent": report.sent, "notify_failed": report.lost}
        if push_subs is not None:
            result |= {
                "push_sent": sum(ch.sent for ch in report.channels),
                "push_failed": sum(ch.lost for ch in report.channels),
            }
    return result


def write_text_atomic(path: Path, text: str) -> None:
    """先寫暫存檔再改名，讀的人不會看到寫到一半的檔。資料夾不存在就 raise。"""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8", newline="\n")
    os.replace(tmp, path)


def run_relay(
    config: Path,
    folder: Path,
    consumer: str | None,
    status: Path | None,
    dsn_env: str,
    env_file: Path | None,
    once: bool,
    bell: bool = False,
    bell_port: int | None = None,
    bus: bool = False,
    account: Path | None = None,
    publish_settings: bool = False,
) -> None:
    """跑中繼程式：資料庫 ↔ 本機資料夾裡的指令檔與回報檔。跟交易程式是不同的程序。

    bell（A-015）：另外開一條連線聽資料庫的通知，有新的指令就馬上跑一輪；bell_port 是聽的時候改連的埠。
    bus（A-019）：也接訊息匯流排——拿「啟動／停止」、把結果寫回去。只有交易程式那一支可以開。
    """
    cfg = load_config(config)
    if cfg.control is None:
        raise ConfigError("設定檔沒有 [control]，沒有東西要中繼")
    if not folder.is_dir():
        raise FileNotFoundError(f"資料夾不存在：{folder}")
    name = consumer or cfg.mode
    if bus and name not in ("sim", "live"):
        raise ValueError(f"--bus 只給交易程式那一支中繼（sim／live），不給 {name}")
    dsn = os.environ.get(dsn_env)
    if not dsn and env_file is not None:
        dsn = env_value(env_file.read_text(encoding="utf-8"), dsn_env)
    if not dsn:
        raise ConfigError(f"環境變數 {dsn_env} 沒有設定")
    db = open_pg(dsn, timeout_s=cfg.control.poll_s)
    doorbell: PgBell | None = None
    if bell and not once:  # 只跑一輪不需要門鈴
        doorbell = open_bell(dsn, timeout_s=cfg.control.poll_s, port=bell_port)
        doorbell.start()

    def ensure() -> None:
        db.ensure()
        db.ensure_requests()  # 遙控指令的表（A-016）；編號用指令表的序號，所以排在後面
        if bus:
            db.ensure_bus()  # 訊息匯流排（A-019）
        if account is not None:
            db.ensure_account()  # 元大帳戶的餘額（A-026）
        if publish_settings:
            db.ensure_settings()  # 交易設定同步到網站（A-027）
        if doorbell is not None:
            db.ensure_bell()  # 建表的時候順便把門鈴的觸發器建好
            if bus:
                db.ensure_bus_bell()

    relay = Relay(
        db,
        name,
        folder,
        cfg.control.poll_s,
        status,
        ensure=ensure,
        requests=db,
        bus=db if bus else None,
        account=account,
        accounts=None if account is None else db,
        settings=config if publish_settings else None,
        settings_db=db if publish_settings else None,
    )
    try:
        run(relay, once=once, bell=doorbell)
    except KeyboardInterrupt:
        print("中繼程式停止")
    finally:
        if doorbell is not None:
            doorbell.close()


def run_trade(
    config: Path,
    folder: Path,
    strategy: str,
    ms_repo: Path | None = None,
    ticks_file: Path | None = None,
    play: Path | None = None,
    day: date | None = None,
    start: str = "08:44:50",
    speed: float = 1.0,
    status: Path | None = None,
    notify: str | None = None,
    env_file: Path | None = None,
    notify_log: Path | None = None,
    push_subs: Path | None = None,
    release_stop: bool = False,
    agent: bool = False,
) -> int:
    """跑模擬交易程式（A-014）：盤中跟著行情檔（--ticks-file），或回放錄好的一天（--play）。正常結束回 0。"""
    cfg = load_config(config)
    if agent and cfg.agent is None:
        raise ConfigError("設定檔沒有 [agent]，不能用 --agent")
    if agent and play is not None:
        raise ValueError("--agent 是盤中常駐用的，不能配 --play（回放）")
    if (ticks_file is None) == (play is None):
        raise ValueError("--ticks-file（盤中跟著讀）與 --play（回放錄好的一天）要給其中一個")
    if push_subs is not None and notify is None:
        raise ValueError("--push-subs 要配 --notify send")
    clock, every = wall_clock, 5.0
    source: TickSource
    if play is not None:
        if day is None:
            raise ValueError("--play 要給 --day（回放哪一天）")
        if notify == "send":
            raise ValueError(
                "回放不發手機通知（那不是現在發生的事）；要看會發什麼用 --notify print"
            )
        rows = read_recorded_day(play, day, cfg.session.start, cfg.session.end)
        first = datetime.combine(day, datetime.strptime(start, "%H:%M:%S").time(), tzinfo=TAIPEI)
        clock = paced_clock(first, speed)
        source = PacedTicks(rows)
        every = 5.0 * speed  # 給網站的狀態照「真的」時間大約每 5 秒寫一次
    else:
        assert ticks_file is not None
        source = FollowFile(ticks_file, wall_clock().date(), cfg.session.start, cfg.session.end)
    notifier = (
        open_notifier(cfg, notify, env_file, notify_log, push_subs, replay=play is not None)
        if notify is not None
        else None
    )
    live_broker: Broker | None = None
    link_step: Callable[[Engine, datetime], None] | None = None
    if cfg.mode == "live":
        if play is not None:
            raise ValueError("真單不能回放")
        # _keep 要留著：放掉了元件的事件就收不到
        live_broker, link_step, _keep = open_live_broker(cfg, env_file, print)
    runner = Runner(
        cfg,
        build_strategy(strategy, cfg, ms_repo),
        source,
        folder,
        strategy,
        clock=clock,
        status=status,
        status_source="replay" if play is not None else "live",
        control=play is None,
        notifier=notifier,
        release_stop=release_stop,
        status_every_s=every,
        standby_at_start=agent and cfg.agent is not None and not cfg.agent.arm_at_open,
        carry_arm_days=cfg.agent.carry_arm_days if agent and cfg.agent is not None else 0,
        stay_listening=agent,
        broker=live_broker,
        link_step=link_step,
    )
    try:
        return 0 if runner.run().ok else 1
    finally:
        if isinstance(live_broker, YuantaBroker):
            live_broker.link.logout()  # 不登出的話，那條登入會佔著元大的名額（同時最多兩條）


def open_live_broker(
    cfg: Config, env_file: Path | None, say: Callable[[str], None]
) -> tuple[Broker, Callable[[Engine, datetime], None], tuple[object, ...]]:
    """真單（A-009）：登入元大、挑期貨帳號，建好元大券商與連線看守。**之後送出的委託都是真的。**

    主機、連接埠、登入逾時、查詢逾時與帳號末碼用 [account] 那一段；斷線後隔 [agent] restart_wait_max_s 秒重新登入一次。
    """
    if cfg.yuanta is None or cfg.yuanta.dry_run:
        raise ConfigError("真單要有 [yuanta]，而且 dry_run = false")
    if cfg.account is None or cfg.agent is None:
        raise ConfigError("真單要有 [account]（元大的主機、連接埠、帳號）與 [agent]")
    leave_repo()
    env = read_env((ENV_ID, ENV_PASSWORD), env_file)
    missing = [name for name in (ENV_ID, ENV_PASSWORD) if name not in env]
    if missing:
        raise ConfigError(f"環境變數沒有設定：{'、'.join(missing)}（可以用 --env-file 指到 .env）")
    acc = cfg.account
    credentials = (env[ENV_ID], env[ENV_PASSWORD])
    opened = open_link()
    logon = opened.link.logon(*credentials, acc.host, acc.port, acc.logon_timeout_s)
    account = pick_account(logon.accounts, acc.account)
    broker = YuantaBroker(
        opened.link,
        cfg.yuanta,
        account,
        cfg.contract.symbol,
        acc.wait_s,
        lambda: datetime.now(TAIPEI),
        say,
    )
    watch = LinkWatch(
        opened.link,
        credentials,
        acc.host,
        acc.port,
        acc.logon_timeout_s,
        cfg.agent.restart_wait_max_s,
        say,
    )
    say(f"真單：已登入元大，帳號末碼 {account.number[-3:]}。之後送出的委託都是真的。")
    # 先查一次部位：之後「剛成交等元大跟上」要拿它當起點；查不到就在這裡結束，不帶著不知道的部位開始
    say(f"真單：元大那邊現在的部位 {broker.position()} 口（多單正、空單負）。")
    return broker, watch.step, opened.keep


def open_alerter(
    cfg: Config, mode: str, env_file: Path | None, notify_log: Path | None
) -> tuple[Alert, Callable[[], None]]:
    """看門程式的通知：一律是「要處理」那一級、不節流（它每種狀況只講一次）。回傳（送、收工）。"""
    if cfg.notify is None:
        raise ConfigError("設定檔沒有 [notify]，不能開通知")
    if mode not in NOTIFY_MODES:
        raise ValueError(f"不認得的通知方式：{mode!r}（可用：{NOTIFY_MODES}）")
    sender: Sender = (
        PrintSender()
        if mode == "print"
        else telegram_from_env(read_env((ENV_TOKEN, ENV_CHAT), env_file), cfg.notify)
    )
    outbox = Outbox.from_config(sender, cfg.notify, on_failure=failure_writer(notify_log))
    outbox.start()
    where, wait_s = where_of(cfg, False), cfg.notify.close_wait_s

    def alert(ts: datetime, head: str, lines: Sequence[str]) -> None:
        message = Message(
            ts, "watchdog", Level.ACT, None, False, where, f"看門程式：{head}", tuple(lines)
        )
        outbox.put(Outgoing(message.ts, message.title, message.text, False))

    return alert, lambda: outbox.close(wait_s)


def run_watchdog(
    config: Path,
    folder: Path,
    ticks_file: Path,
    status: Path,
    notify: str | None,
    env_file: Path | None,
    notify_log: Path | None,
    control_dir: Path | None = None,
    account_out: Path | None = None,
) -> None:
    """跑獨立看門程式（A-020）：盯交易程式的心跳、行情、部位，與沒人回報的遠端停止。"""
    cfg = load_config(config)
    if cfg.watchdog is None or cfg.control is None:
        raise ConfigError("設定檔沒有 [watchdog] 與 [control]，不能跑看門程式")
    # 遠端停止的備援讀哪個資料夾：預設是交易程式資料夾底下的；真單的看門程式跟模擬共用同一份（同一張停止指令）
    own = control_dir if control_dir is not None else folder / WATCHDOG_DIR
    if not folder.is_dir() or not own.is_dir():
        raise FileNotFoundError(f"資料夾不存在：{own}")
    alert: Alert = lambda ts, head, lines: None  # noqa: E731
    finish: Callable[[], None] = lambda: None  # noqa: E731
    if notify is not None:
        alert, finish = open_alerter(cfg, notify, env_file, notify_log)
    broker: WatchBroker = (
        open_watch_broker(cfg, env_file, ticks_file) if cfg.mode == "live" else SimWatchBroker()
    )
    balance: AccountWatch | None = None
    if (
        account_out is not None
        and isinstance(broker, YuantaWatchBroker)
        and cfg.account is not None
    ):
        balance = AccountWatch(
            broker.link, cfg.account, broker.credentials, account_out, wall_clock,
            account=broker.account, shared=True,
        )  # fmt: skip
    next_balance = wall_clock()
    dog = Watchdog(
        cfg,
        folder,
        ticks_file,
        status,
        broker,
        FileControl(own, cfg.control.stale_s),
        alert,
    )
    print(
        f"看門程式開始：盯 {folder}（心跳 {cfg.watchdog.heartbeat_stale_s:g} 秒、"
        f"行情 {cfg.watchdog.tick_stale_s:g} 秒、遠端停止等主程式 {cfg.watchdog.stop_grace_s:g} 秒）。"
        + (
            "真單：自己登入元大查部位，出事時刪單、用市價平倉。"
            if cfg.mode == "live"
            else "模擬：沒有另一個帳可以對，出事時只能要求交易程式停手。"
        )
    )
    try:
        while True:
            now = wall_clock()
            dog.step(now)
            if balance is not None and cfg.account is not None and now >= next_balance:
                balance.step()
                next_balance = now + timedelta(seconds=cfg.account.every_s)
            time_module.sleep(cfg.watchdog.check_s)
    except KeyboardInterrupt:
        print("看門程式停止")
    finally:
        if isinstance(broker, YuantaWatchBroker):
            broker.link.logout()  # 不登出的話，那條登入會佔著元大的名額（同時最多兩條）
        finish()


def last_recorded_price(ticks_file: Path, tail_bytes: int = 400) -> float | None:
    """逐筆檔最後一筆完整的成交價；檔案不在、還沒有成交、讀不懂都回 None（呼叫的人照市價送）。"""
    try:
        with ticks_file.open("rb") as fh:
            fh.seek(0, 2)
            fh.seek(max(0, fh.tell() - tail_bytes))
            lines = fh.read().decode("utf-8", errors="replace").split("\n")
    except OSError:
        return None
    for line in reversed(lines[:-1]):  # 最後一段可能還沒寫完
        cells = line.split(",")
        if len(cells) >= 2:
            try:
                return float(cells[1])
            except ValueError:
                return None
    return None


def open_watch_broker(
    cfg: Config, env_file: Path | None, ticks_file: Path | None = None
) -> YuantaWatchBroker:
    """看門程式的真單版：自己登入元大（跟真單交易程式是不同的登入）。"""
    if cfg.yuanta is None or cfg.account is None or cfg.watchdog is None:
        raise ConfigError("真單的看門程式要有 [yuanta]、[account]、[watchdog]")
    if cfg.watchdog.position_check_s is None:
        raise ConfigError("真單的看門程式要設 [watchdog] position_check_s")
    leave_repo()
    env = read_env((ENV_ID, ENV_PASSWORD), env_file)
    missing = [name for name in (ENV_ID, ENV_PASSWORD) if name not in env]
    if missing:
        raise ConfigError(f"環境變數沒有設定：{'、'.join(missing)}（可以用 --env-file 指到 .env）")
    acc = cfg.account
    credentials = (env[ENV_ID], env[ENV_PASSWORD])
    opened = open_link()
    logon = opened.link.logon(*credentials, acc.host, acc.port, acc.logon_timeout_s)
    _KEEP.append(opened.keep)  # 放掉了元件的事件就收不到
    return YuantaWatchBroker(
        opened.link, cfg.yuanta, pick_account(logon.accounts, acc.account), cfg.contract.symbol,
        credentials, acc.host, acc.port, acc.logon_timeout_s, acc.wait_s, cfg.watchdog.position_check_s,
        lambda: datetime.now(TAIPEI),
        last_price=(lambda: None)
        if ticks_file is None
        else (lambda: last_recorded_price(ticks_file)),
    )  # fmt: skip


_KEEP: list[tuple[object, ...]] = []


def run_agent(
    config: Path,
    base: Path,
    strategy: str,
    ms_repo: Path | None,
    dsn_env: str,
    ticks_dsn_env: str,
    env_file: Path | None,
    bell_port: int | None,
    notify: str | None,
    quote_exe: Path | None = None,
    live_config: Path | None = None,
) -> int:
    """跑常駐的交易 agent（A-019）：行情中繼、指令中繼、交易程式、看門程式一起開，一直顧著。"""
    cfg = load_config(config)
    if cfg.agent is None or cfg.watchdog is None or cfg.control is None:
        raise ConfigError("常駐的 agent 要設定檔有 [agent]、[watchdog]、[control]")
    if cfg.mode != "sim":
        raise ConfigError(
            "agent 的主設定檔要是模擬的；真單用啟動設定檔的 live_config（桌面程式的「真單送出」）另外開"
        )
    if not base.is_dir():
        raise FileNotFoundError(f"資料夾不存在：{base}")
    setup = AgentSetup(
        python=sys.executable,
        frozen=is_frozen(),
        config=config.resolve(),
        base=base.resolve(),
        strategy=strategy,
        mode=cfg.mode,
        dsn_env=dsn_env,
        ticks_dsn_env=ticks_dsn_env,
        ms_repo=ms_repo,
        env_file=env_file,
        bell_port=bell_port,
        notify=notify,
        account=cfg.account is not None,
        quote_exe=quote_exe if cfg.yuanta_quote is not None else None,
        live_config=None if live_config is None else live_config.resolve(),
    )
    if live_config is not None:
        # 先讀一次：真單設定檔不合格（例如送出的開關還關著）就整個 agent 不開，不要開到一半才發現
        live_cfg = load_config(live_config)
        if live_cfg.mode != "live":
            raise ConfigError(f"live_config 指到的不是真單設定檔（mode = {live_cfg.mode!r}）")
        if quote_exe is None:
            raise ConfigError("真單要看元大行情：啟動設定檔要有 quote_exe")
    if quote_exe is not None and not quote_exe.is_file():
        raise ConfigError(f"找不到元大行情程式：{quote_exe}")
    agent_cfg, session_end = cfg.agent, cfg.session.end
    supervisor = Supervisor(
        agent_cfg,
        lambda day: day_plan(setup, agent_cfg, session_end, day),
        # 子程序的指令列全部是絕對路徑；工作資料夾用資料夾本身（打包成 exe 之後沒有原始碼的資料夾可以用）
        workdir=base.resolve(),
        say=agent_log(base.resolve() / AGENT_LOG),
    )
    start = "每天一開始就運作" if agent_cfg.arm_at_open else "每天從待命開始，要按「啟動」才交易"
    supervisor.say(
        f"交易 agent 開始（{cfg.contract.symbol}、策略 {strategy}、模擬）：{start}。"
        f"交易程式每天 {agent_cfg.trader_start:%H:%M} 開。紀錄在 {base} 底下每天一個資料夾。Ctrl+C 結束。"
    )
    run_supervisor(supervisor)
    return 0


AGENT_LOG = "agent.log"
YUANTA_WORKDIR = "yuanta"  # 安裝好的版本查元大帳戶時的工作資料夾（在安裝資料夾裡）


def agent_log(path: Path) -> Callable[[str], None]:
    """agent 自己的紀錄（A-024）：印在視窗上，同時接在 agent.log 後面（每行前面加日期時間，只增不改）。"""

    def say(text: str) -> None:
        print(text, flush=True)
        with path.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(f"{datetime.now(TAIPEI):%Y-%m-%d %H:%M:%S} {text}\n")

    return say


def is_frozen() -> bool:
    """現在是不是打包好的 exe（PyInstaller）在跑。"""
    return bool(getattr(sys, "frozen", False))


LAUNCH_NAME = "launch.toml"
LAUNCH_PATHS = (
    "config",
    "dir",
    "ms_repo",
    "env_file",
    "quote_exe",
    "live_config",
)  # 這幾項是路徑：相對的話，相對於設定檔所在的資料夾
LAUNCH_NEEDED = ("config", "dir", "strategy", "dsn_env")


def read_launch(file: Path) -> dict[str, object]:
    """讀啟動設定檔（A-023）：`agent` 那一行的參數寫成一個檔，安裝好的程式雙擊就能開，不用記指令。"""
    if not file.is_file():
        raise FileNotFoundError(f"找不到啟動設定檔：{file}")
    try:
        raw = tomllib.loads(file.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"啟動設定檔 {file} 的格式不對：{exc}") from exc
    known = {
        *LAUNCH_NEEDED,
        "ms_repo",
        "env_file",
        "ticks_dsn_env",
        "bell_port",
        "notify",
        "quote_exe",
        "live_config",
    }
    extra = sorted(set(raw) - known)
    if extra:
        raise ConfigError(f"啟動設定檔 {file} 有不認得的項目：{extra}")
    missing = [key for key in LAUNCH_NEEDED if not raw.get(key)]
    if missing:
        raise ConfigError(f"啟動設定檔 {file} 少了：{missing}")
    if raw["strategy"] not in STRATEGIES:
        raise ConfigError(f"啟動設定檔的 strategy 要是 {STRATEGIES} 其中之一：{raw['strategy']!r}")
    if raw.get("notify") is not None and raw["notify"] not in NOTIFY_MODES:
        raise ConfigError(f"啟動設定檔的 notify 要是 {NOTIFY_MODES} 其中之一：{raw['notify']!r}")
    port = raw.get("bell_port")
    if port is not None and (not isinstance(port, int) or isinstance(port, bool)):
        raise ConfigError(f"啟動設定檔的 bell_port 要是整數：{port!r}")
    out: dict[str, object] = dict(raw)
    for key in LAUNCH_PATHS:
        if raw.get(key) is not None:
            path = Path(str(raw[key]))
            out[key] = path if path.is_absolute() else (file.parent / path).resolve()
    return out


def run_launch(file: Path | None) -> int:
    """照啟動設定檔開常駐的 agent。沒給檔案：打包好的 exe 用自己旁邊的 launch.toml。"""
    if file is None:
        if not is_frozen():
            raise ConfigError("沒有打包成 exe 的時候，launch 要用 --file 指明啟動設定檔")
        file = Path(sys.executable).resolve().parent / LAUNCH_NAME
    args = read_launch(file)
    base = args["dir"]
    assert isinstance(base, Path) and isinstance(args["config"], Path)
    base.mkdir(parents=True, exist_ok=True)  # 第一次開：資料夾還沒有就建
    ms_repo, env_file, port = args.get("ms_repo"), args.get("env_file"), args.get("bell_port")
    quote_exe, live_config = args.get("quote_exe"), args.get("live_config")
    return run_agent(
        args["config"],
        base,
        str(args["strategy"]),
        ms_repo if isinstance(ms_repo, Path) else None,
        str(args["dsn_env"]),
        str(args.get("ticks_dsn_env") or "TWQUANT_PG_DSN"),
        env_file if isinstance(env_file, Path) else None,
        port if isinstance(port, int) else None,
        None if args.get("notify") is None else str(args["notify"]),
        # 元大行情（A-008）：啟動設定檔有寫才帶
        **({"quote_exe": quote_exe} if isinstance(quote_exe, Path) else {}),
        # 真單（A-009）：啟動設定檔有寫才帶
        **({"live_config": live_config} if isinstance(live_config, Path) else {}),
    )


def run_ticks(
    config: Path,
    out: Path,
    dsn_env: str,
    env_file: Path | None,
    day: date | None,
    symbol: str | None,
    poll_s: float,
    once: bool,
) -> None:
    """跑行情中繼（A-014）：本機資料庫裡富邦錄的逐筆 → 檔案。跟交易程式是不同的程序。"""
    cfg = load_config(config)
    if not out.parent.is_dir():
        raise FileNotFoundError(f"資料夾不存在：{out.parent}")
    dsn = os.environ.get(dsn_env)
    if not dsn and env_file is not None:
        dsn = env_value(env_file.read_text(encoding="utf-8"), dsn_env)
    if not dsn:
        raise ConfigError(f"環境變數 {dsn_env} 沒有設定")
    day = day or datetime.now(TAIPEI).date()
    relay = TickRelay(
        open_tick_db(dsn, timeout_s=10.0),
        day,
        symbol or fubon_symbol(cfg.contract.symbol, day),
        out,
    )
    check = None
    agent = cfg.agent
    if agent is not None and agent.record_late_s is not None and agent.record_gap_s is not None:
        check = RecordCheck(
            cfg.session.start, cfg.session.end, agent.record_late_s, agent.record_gap_s
        )
    try:
        run_tick_relay(relay, poll_s, once=once, check=check)
    except KeyboardInterrupt:
        print("行情中繼停止")


def run_account(config: Path, out: Path, env_file: Path | None, once: bool) -> int:
    """元大帳戶的餘額（A-026）：定時登入查權益數與未平倉，寫成 account.json。只查詢，不下單。"""
    cfg = load_config(config)
    if cfg.account is None:
        raise ConfigError("設定檔沒有 [account]")
    if not out.parent.is_dir():
        raise FileNotFoundError(f"資料夾不存在：{out.parent}")
    leave_repo()
    env = read_env((ENV_ID, ENV_PASSWORD), env_file)
    missing = [name for name in (ENV_ID, ENV_PASSWORD) if name not in env]
    if missing:
        raise ConfigError(f"環境變數沒有設定：{'、'.join(missing)}（可以用 --env-file 指到 .env）")
    opened = open_link()
    watch = AccountWatch(
        opened.link,
        cfg.account,
        (env[ENV_ID], env[ENV_PASSWORD]),
        out,
        lambda: datetime.now(TAIPEI),
    )
    print(
        f"元大帳戶餘額：每 {cfg.account.every_s:g} 秒查一次 → {out}（只查詢，不下單）", flush=True
    )
    try:
        run_account_loop(watch, once=once, say=lambda text: print(text, flush=True))
    except KeyboardInterrupt:
        print("帳戶餘額停止")
    return 0


def leave_repo() -> None:
    """要開元大元件之前：打包好的版本換到安裝資料夾裡專用的子資料夾；最後還在程式庫裡面就拒絕。

    agent 開子程序時的工作資料夾是紀錄資料夾（可能在程式庫底下），元大的元件會在執行的資料夾寫記錄檔。
    """
    if is_frozen():
        home = Path(sys.executable).resolve().parent / YUANTA_WORKDIR
        home.mkdir(exist_ok=True)
        os.chdir(home)
    if inside_repo(Path.cwd()):
        raise ConfigError("請在程式庫以外的資料夾跑（元大的元件會在執行的資料夾寫記錄檔）")


def run_yuanta_ticks(config: Path, out: Path, env_file: Path | None, seconds: float | None) -> int:
    """元大行情（A-008）：登入行情主機、訂閱近月，把逐筆接到 out 後面，跟到這一盤結束。只收行情，不下單。

    要用 32 位元的 Python（行情元件是 32 位元）。seconds：只跑這麼久（試的時候用）。
    兩盤之間回 0；連線斷了、太久沒有報價丟例外（回非 0），由 agent 重開。
    """
    from autotrade.feed.yuanta_quote import TickMaker
    from autotrade.feed.yuanta_quote_link import (
        next_session_start,
        open_feed,
        session_at,
        wait_after_refusal,
    )
    from autotrade.feed.yuanta_quote_link import run as run_quote

    cfg = load_config(config)
    if cfg.yuanta is None or cfg.yuanta_quote is None:
        raise ConfigError("設定檔要有 [yuanta] 與 [yuanta_quote]")
    if not out.parent.is_dir():
        raise FileNotFoundError(f"資料夾不存在：{out.parent}")
    leave_repo()
    env = read_env((ENV_ID, ENV_PASSWORD), env_file)
    missing = [name for name in (ENV_ID, ENV_PASSWORD) if name not in env]
    if missing:
        raise ConfigError(f"環境變數沒有設定：{'、'.join(missing)}（可以用 --env-file 指到 .env）")
    now = datetime.now(TAIPEI)
    session = session_at(now, cfg.yuanta_quote)
    if session is None:
        if seconds is not None:
            print(f"{now:%H:%M:%S} 現在兩盤之間，沒有行情要收", flush=True)
            return 0
        # agent 開的：等到下一盤開始再連（結束的話 agent 會一直重開）
        start = next_session_start(now, cfg.yuanta_quote)
        print(f"{now:%H:%M:%S} 現在兩盤之間，等到 {start:%m-%d %H:%M} 再連元大行情", flush=True)
        while datetime.now(TAIPEI) < start:
            time_module.sleep(
                min(
                    cfg.yuanta_quote.poll_s * 30,
                    (start - datetime.now(TAIPEI)).total_seconds() + 0.5,
                )
            )
        now = datetime.now(TAIPEI)
        session = session_at(now, cfg.yuanta_quote)
        if session is None:
            raise YuantaLinkError(f"等到 {start:%H:%M} 還不在任何一盤裡（設定檔的時間不對？）")
    symbol = front_month_code(cfg.yuanta.product, now.date())
    feed, _keep = open_feed(out, lambda text: print(text, flush=True))
    try:
        feed.logon(
            env[ENV_ID],
            env[ENV_PASSWORD],
            cfg.yuanta_quote.host,
            session,
            cfg.yuanta_quote.logon_timeout_s,
        )
    except YuantaLinkError as exc:
        if seconds is None:  # agent 開的：結束了會被重開，先等
            wait_after_refusal(
                str(exc),
                cfg.yuanta_quote.logon_retry_wait_s,
                lambda: datetime.now(TAIPEI),
                time_module.sleep,
                lambda text: print(text, flush=True),
            )
        raise
    feed.subscribe(symbol, session)
    print(
        f"{now:%H:%M:%S} 元大行情：{session.name} {symbol} → {out}（只收行情，不下單；到 {session.ends:%m-%d %H:%M}）",
        flush=True,
    )
    stop_at = None if seconds is None else now + timedelta(seconds=seconds)
    run_quote(
        feed,
        TickMaker(symbol),
        session,
        cfg.yuanta_quote.stale_s,
        cfg.yuanta_quote.poll_s,
        lambda: datetime.now(TAIPEI),
        stop_at,
    )
    print(f"{datetime.now(TAIPEI):%H:%M:%S} 元大行情結束：這次寫了 {feed.written} 筆", flush=True)
    return 0


def typed_or_nothing(ask: Callable[[str], str]) -> Callable[[str], str]:
    """問一句話；輸入已經到底（沒有人在打字）就當成什麼都沒打，也就是不送。"""

    def asked(question: str) -> str:
        try:
            return ask(question)
        except EOFError:
            return ""

    return asked


def inside_repo(folder: Path) -> bool:
    """這個資料夾是不是在某個 git 程式庫裡面。"""
    return any((parent / ".git").exists() for parent in (folder, *folder.parents))


def run_yuanta_verify(
    config: Path | None,
    env_file: Path | None,
    agent_dir: Path | None,
    account: str | None,
    log: Path | None,
    component_only: bool,
    keyboard: Callable[[], bool] = lambda: sys.stdin.isatty(),
    ask: Callable[[str], str] = input,
) -> int:
    """元大驗證（A-009 第二段、D-233）：在正式帳戶掛 1 口很遠的買進限價單、收回報、刪掉。

    **會送出真的委託**，所以要有人坐在鍵盤前確認才跑；回 0＝沒送或乾淨收場，1＝要人去看，2＝不能跑。
    """
    if inside_repo(Path.cwd()):
        print(
            "請換到程式庫以外的資料夾再跑（元大的元件會在執行的資料夾寫記錄檔）。例：cd C:\\t\\yuanta"
        )
        return 2
    if component_only:
        open_link()
        print("元件建立成功、事件接上了（沒有連線、沒有登入）。")
        return 0
    if config is None or agent_dir is None:
        raise ConfigError("要給 --config 與 --agent-dir")
    cfg = load_config(config)
    if cfg.yuanta is None or cfg.yuanta_verify is None:
        raise ConfigError("設定檔要有 [yuanta] 與 [yuanta_verify]")
    if not keyboard():
        print("這支指令會送出真的委託，要有人在鍵盤前確認；現在的輸入不是鍵盤，不跑。")
        return 2
    env = read_env((ENV_ID, ENV_PASSWORD), env_file)
    missing = [name for name in (ENV_ID, ENV_PASSWORD) if name not in env]
    if missing:
        raise ConfigError(f"環境變數沒有設定：{'、'.join(missing)}（可以用 --env-file 指到 .env）")
    say = print if log is None else agent_log(log)
    ticks = agent_dir / f"{datetime.now(TAIPEI):%Y-%m-%d}" / TICKS_NAME
    try:
        opened = open_link()
        verdict = run_verify(
            opened.link,
            cfg.yuanta,
            cfg.yuanta_verify,
            (env[ENV_ID], env[ENV_PASSWORD]),
            lambda: last_trade(ticks),
            typed_or_nothing(ask),
            say,
            lambda: datetime.now(TAIPEI),
            account,
        )
    except (VerifyRefused, YuantaLinkError, YuantaFormatError) as exc:
        say(f"沒有送出任何委託：{exc}")
        return 2
    for line in summary(verdict):
        say(line)
    return 1 if verdict.may_rest or verdict.filled else 0


def run_notify_test(
    config: Path,
    env_file: Path | None,
    level: str,
    channel: str = "telegram",
    push_subs: Path | None = None,
) -> int:
    """送一則測試通知到手機；送出去回 0，沒送出去印出原因並回 1。"""
    cfg = load_config(config)
    if cfg.notify is None:
        raise ConfigError("設定檔沒有 [notify]，不能送測試通知")
    message = sample(datetime.now(TAIPEI), Level[level.upper()], where_of(cfg, replay=False))
    if channel == "push":
        if push_subs is None:
            raise ConfigError(
                "--channel push 要給 --push-subs（tools/pull_push_subs.py 拉下來的訂閱檔）"
            )
        failed = 0
        for device in load_push_senders(cfg, push_subs, env_file):
            try:
                device.send(message.text, silent=False)
            except SendError as exc:
                failed += 1
                print(f"{device.host}：沒送出去（{exc.reason}）")
                continue
            print(f"{device.host}：已送出")
        return 1 if failed else 0
    sender = telegram_from_env(read_env((ENV_TOKEN, ENV_CHAT), env_file), cfg.notify)
    silent = cfg.notify.quiet_routine and message.level is Level.INFO
    try:
        sender.send(message.text, silent=silent)
    except SendError as exc:
        print(f"測試通知沒送出去：{exc.reason}")
        return 1
    print("已送出 1 則測試通知，請看手機的 Telegram。")
    return 0


def run_notify_setup(config: Path, env_file: Path | None) -> int:
    """請機器人在 Telegram 裡回覆每個跟它說過話的人自己的收件代號（不印在電腦上）。"""
    cfg = load_config(config)
    if cfg.notify is None:
        raise ConfigError("設定檔沒有 [notify]")
    token = read_env((ENV_TOKEN,), env_file).get(ENV_TOKEN, "")
    try:
        told = telegram_tell_chat_ids(token, cfg.notify.timeout_s)
    except SendError as exc:
        print(f"沒辦法問 Telegram：{exc.reason}")
        return 1
    if told == 0:
        print(
            "還沒有人跟機器人說過話。請在手機的 Telegram 打開你的機器人，"
            "按「開始」（或傳任何一句話），再執行一次。"
        )
        return 1
    print(
        f"機器人在 Telegram 回覆了 {told} 個人。請把手機上看到的那串數字放進 .env 的 {ENV_CHAT}，"
        "再執行 notify-test。"
    )
    return 0


def run_drill(
    config: Path,
    ticks: Path,
    day: date,
    start: str,
    folder: Path,
    minutes: float,
    speed: float,
    status: Path | None,
    feed: str = "taifex",
) -> int:
    """演練遠端緊急停止：模擬券商、買 1 口抱著，等網站按停止。全程不碰券商。"""
    cfg = drill_config(load_config(config))
    prices = load_prices(cfg, ticks, day, datetime.strptime(start, "%H:%M:%S").time(), feed)
    print(
        f"演練開始：{cfg.contract.symbol} 用 {day} {start} 之後的價格（{len(prices)} 筆，{speed:g} 倍速），"
        f"最多 {minutes:g} 分鐘。等一下會先買 1 口；請在網站按「緊急停止」。Ctrl+C 結束。"
    )
    drill = Drill(cfg, prices, folder, speed=speed, status=status)
    try:
        report = drill.run(minutes * 60)
    except KeyboardInterrupt:
        print("演練中斷")
        return 1
    halted = "已停手" if report.halt else "沒有停手"
    print(
        f"演練結束：播了 {report.ticks} 筆行情；收到 {report.stops} 次遠端停止；{halted}；"
        f"帳上 {report.position} 口"
    )
    return 0


def run_admin(
    config_dir: Path,
    data_dir: Path,
    ticks_dir: Path | None,
    env_file: Path | None,
    port: int,
    open_browser: bool,
    recorded_dir: Path | None = None,
    ms_repo: Path | None = None,
    bell_ports: dict[str, int] | None = None,
    remote: tuple[str, str] | None = None,
) -> int:
    """開本機後台（只聽 127.0.0.1），按 Ctrl+C 結束；結束時把還在跑的演練一起停掉。

    remote（A-017）：（放連線字串的環境變數名、設定檔名）＝讓網站可以啟動／結束交易程式，而且只能啟動那一份設定。
    """
    from autotrade.admin import Admin, serve
    from autotrade.jobs import Jobs

    for folder in (config_dir, data_dir):
        if not folder.is_dir():
            raise FileNotFoundError(f"資料夾不存在：{folder}")
    # 開出來的程式在套件的資料夾裡執行，不是這裡；路徑先換成完整的，才不會指到別的地方
    config_dir, data_dir = config_dir.resolve(), data_dir.resolve()
    ticks_dir = None if ticks_dir is None else ticks_dir.resolve()
    recorded_dir = None if recorded_dir is None else recorded_dir.resolve()
    env_file = None if env_file is None else env_file.resolve()
    ms_repo = None if ms_repo is None else ms_repo.resolve()
    admin = Admin(
        config_dir,
        ticks_dir,
        Jobs(data_dir, env_file=env_file, bell_ports=bell_ports or {}),
        recorded_dir=recorded_dir,
        ms_repo=ms_repo,
    )
    server = serve(admin, port)
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    admin.console.say(f"後台開好了：{url}（只有這台電腦連得到；Ctrl+C 結束）")
    info = admin.process
    admin.console.say(f"執行的程式：{info['script']}（程序編號 {info['pid']}）")
    admin.console.say(f"用的 Python：{info['python']}")
    admin.console.say(f"在哪個資料夾執行：{info['cwd']}")
    admin.console.say(f"設定檔資料夾：{config_dir.resolve()}；演練資料夾：{data_dir.resolve()}")
    if remote is not None:
        admin.enable_remote(remote[1], remote[0])
    if open_browser:
        import webbrowser

        webbrowser.open(url)
    watching = admin.start_watcher()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        admin.console.say("後台關閉")
    finally:
        watching.set()
        server.server_close()
        admin.jobs.close()
    return 0


REMOTE_DSN_ENVS = ("TWQUANT_PG_DSN", "TWQUANT_SUPABASE_DSN")  # 同 jobs.DSN_ENVS（本機、雲端）


def bell_port_arg(text: str) -> tuple[str, int]:
    """admin --bell-port 的一筆：「環境變數名=埠」。"""
    from autotrade.jobs import DSN_ENVS

    name, sep, port = text.partition("=")
    if not sep or name not in DSN_ENVS or not port.isdigit():
        raise argparse.ArgumentTypeError(
            f"要寫成「環境變數名=埠」，環境變數名只能是 {DSN_ENVS}：{text!r}"
        )
    return name, int(port)


def main(argv: Sequence[str] | None = None) -> int:
    """進入點。"""
    parser = argparse.ArgumentParser(prog="autotrade", description="獨立的程式交易系統")
    sub = parser.add_subparsers(dest="command", required=True)
    check = sub.add_parser("check-config", help="讀設定檔並驗證")
    check.add_argument("config", type=Path)
    replay = sub.add_parser("replay", help="用期交所逐筆檔重播一天（模擬券商）")
    replay.add_argument("--config", type=Path, required=True)
    replay.add_argument(
        "--ticks",
        type=Path,
        required=True,
        help="期交所 Daily_*.csv，或 --feed recorded 時的錄製檔",
    )
    replay.add_argument(
        "--feed",
        choices=FEEDS,
        default="taifex",
        help="taifex＝期交所盤後逐筆檔；recorded＝富邦即時錄下來的（tools/export_recorded_ticks.py 匯出）",
    )
    replay.add_argument("--day", type=date.fromisoformat, required=True)
    replay.add_argument("--strategy", choices=sorted(STRATEGIES), required=True)
    replay.add_argument("--ms-repo", type=Path, help="網友原版 Momentum_Scalping 的資料夾")
    replay.add_argument("--journal", type=Path, help="事件日誌要寫到哪個檔案（請給絕對路徑）")
    replay.add_argument("--status-out", type=Path, help="給網站的狀態檔要寫到哪（請給絕對路徑）")
    replay.add_argument(
        "--notify",
        choices=sorted(NOTIFY_MODES),
        help="那一天的通知：print 印在畫面上（不連網）、send 真的送到手機",
    )
    replay.add_argument("--notify-log", type=Path, help="沒送出去的通知記到哪個檔案（絕對路徑）")
    replay.add_argument(
        "--push-subs", type=Path, help="另外送網站推播：tools/pull_push_subs.py 拉下來的訂閱檔"
    )
    relay = sub.add_parser("relay", help="中繼程式：把遠端停止指令拿下來、把結果與狀態送上去")
    relay.add_argument(
        "--account", type=Path, help="元大帳戶餘額的檔（account 指令寫的），有變就送上去"
    )
    relay.add_argument(
        "--publish-settings", action="store_true", help="交易設定檔一變就把重點送上網站（A-027）"
    )
    relay.add_argument("--config", type=Path, required=True)
    relay.add_argument("--dir", type=Path, required=True, help="跟交易程式共用的資料夾（絕對路徑）")
    relay.add_argument(
        "--consumer", choices=RELAY_NAMES, help="預設用設定檔的 mode；admin＝後台的遙控中繼"
    )
    relay.add_argument("--status", type=Path, help="狀態檔；有更新就送上去")
    relay.add_argument("--dsn-env", default="TWQUANT_PG_DSN", help="放連線字串的環境變數名稱")
    relay.add_argument("--env-file", type=Path, help="環境變數沒設時，改從這個 .env 讀同名的變數")
    relay.add_argument("--once", action="store_true", help="只跑一輪就結束")
    relay.add_argument(
        "--bell", action="store_true", help="開門鈴：資料庫一有新的指令就馬上去拿，不等下一次輪詢"
    )
    relay.add_argument(
        "--bell-port",
        type=int,
        help="聽門鈴時改連這個埠（Supabase 的連線池要 5432；平常用的 6543 聽不到）",
    )
    relay.add_argument(
        "--bus", action="store_true", help="也接訊息匯流排：拿啟動／停止、把結果寫回去（A-019）"
    )
    trade = sub.add_parser(
        "run", help="模擬交易程式：盤中跟著行情跑策略、聽遠端緊急停止、把狀態寫給網站"
    )
    trade.add_argument("--config", type=Path, required=True)
    trade.add_argument(
        "--dir", type=Path, required=True, help="這一天的工作資料夾（跟兩支中繼程式共用，絕對路徑）"
    )
    trade.add_argument("--strategy", choices=sorted(STRATEGIES), required=True)
    trade.add_argument("--ms-repo", type=Path, help="網友原版 Momentum_Scalping 的資料夾")
    trade.add_argument("--ticks-file", type=Path, help="盤中：行情中繼寫的逐筆檔（跟著讀）")
    trade.add_argument("--play", type=Path, help="回放：富邦錄的某一天（A-013 的匯出檔）")
    trade.add_argument("--day", type=date.fromisoformat, help="回放哪一天")
    trade.add_argument("--from", dest="start", default="08:44:50", help="回放從幾點開始")
    trade.add_argument("--speed", type=float, default=1.0, help="回放幾倍速")
    trade.add_argument("--status", type=Path, help="給網站的狀態檔（絕對路徑）")
    trade.add_argument(
        "--notify", choices=sorted(NOTIFY_MODES), help="通知：print 印出來、send 送到手機"
    )
    trade.add_argument("--env-file", type=Path, help="放通知金鑰的 .env")
    trade.add_argument("--notify-log", type=Path, help="沒送出去的通知記到哪個檔案（絕對路徑）")
    trade.add_argument("--push-subs", type=Path, help="另外送網站推播的訂閱檔")
    trade.add_argument(
        "--release-stop", action="store_true", help="解除今天稍早按過的遠端緊急停止，照常交易"
    )
    trade.add_argument(
        "--agent",
        action="store_true",
        help="由常駐的 agent 開的：照 [agent] 決定今天從待命還是運作開始",
    )
    agent = sub.add_parser("agent", help="常駐的交易 agent：把行情、指令、交易、看門一起開起來顧著")
    agent.add_argument("--config", type=Path, required=True)
    agent.add_argument("--dir", type=Path, required=True, help="資料夾（絕對路徑）；底下每天一個")
    agent.add_argument("--strategy", choices=sorted(STRATEGIES), required=True)
    agent.add_argument("--ms-repo", type=Path, help="網友原版 Momentum_Scalping 的資料夾")
    agent.add_argument(
        "--dsn-env", required=True, help="指令中繼連的資料庫：放連線字串的環境變數名稱"
    )
    agent.add_argument(
        "--ticks-dsn-env", default="TWQUANT_PG_DSN", help="行情中繼讀的資料庫（富邦錄的逐筆）"
    )
    agent.add_argument("--env-file", type=Path, help="環境變數沒設時，從這個 .env 讀")
    agent.add_argument("--bell-port", type=int, help="聽門鈴時改連這個埠（Supabase 連線池用 5432）")
    agent.add_argument("--notify", choices=sorted(NOTIFY_MODES), help="發通知：send＝真的送")
    launch = sub.add_parser(
        "launch", help="照啟動設定檔（launch.toml）開常駐的 agent：安裝好的程式用這個"
    )
    launch.add_argument(
        "--file", type=Path, help="啟動設定檔；打包好的 exe 預設用自己旁邊的 launch.toml"
    )
    watch = sub.add_parser(
        "watchdog", help="獨立看門程式：盯交易程式的心跳、行情、沒人回報的遠端停止"
    )
    watch.add_argument("--config", type=Path, required=True)
    watch.add_argument("--dir", type=Path, required=True, help="交易程式的資料夾（絕對路徑）")
    watch.add_argument("--ticks-file", type=Path, required=True)
    watch.add_argument("--status", type=Path, required=True)
    watch.add_argument("--notify", choices=sorted(NOTIFY_MODES))
    watch.add_argument("--env-file", type=Path)
    watch.add_argument("--notify-log", type=Path)
    watch.add_argument(
        "--control-dir", type=Path, help="遠端停止備援的資料夾（預設是 --dir 底下的 watchdog）"
    )
    watch.add_argument(
        "--account-out",
        type=Path,
        help="真單：用看門程式的元大連線順便查餘額，寫到這個檔（agent 真單開著時用）",
    )
    ticks = sub.add_parser(
        "ticks", help="行情中繼：本機資料庫裡富邦錄的逐筆 → 檔案，給交易程式跟著讀"
    )
    ticks.add_argument("--config", type=Path, required=True)
    ticks.add_argument("--out", type=Path, required=True, help="逐筆檔要寫到哪（絕對路徑）")
    ticks.add_argument("--dsn-env", default="TWQUANT_PG_DSN", help="放連線字串的環境變數名稱")
    ticks.add_argument("--env-file", type=Path, help="環境變數沒設時，從這個 .env 讀")
    ticks.add_argument("--day", type=date.fromisoformat, help="哪一天（預設今天）")
    ticks.add_argument("--symbol", help="富邦商品代碼（預設照日期算主力月份，例 TMFK6）")
    ticks.add_argument("--poll", type=float, default=0.5, help="多久查一次資料庫（秒）")
    ticks.add_argument("--once", action="store_true", help="只查一次就結束")
    drill = sub.add_parser("drill", help="演練遠端緊急停止：模擬券商、買 1 口抱著，等網站按停止")
    drill.add_argument("--config", type=Path, required=True)
    drill.add_argument(
        "--ticks", type=Path, required=True, help="拿它的價格：期交所 Daily_*.csv，或錄製檔"
    )
    drill.add_argument(
        "--feed", choices=FEEDS, default="taifex", help="recorded＝富邦即時錄下來的（A-013）"
    )
    drill.add_argument("--day", type=date.fromisoformat, required=True)
    drill.add_argument("--from", dest="start", default="09:00:00", help="從那一天的幾點開始播")
    drill.add_argument("--dir", type=Path, required=True, help="跟中繼程式共用的資料夾（絕對路徑）")
    drill.add_argument("--minutes", type=float, default=10.0, help="最多跑幾分鐘")
    drill.add_argument("--speed", type=float, default=1.0, help="幾倍速播價格")
    drill.add_argument(
        "--status", type=Path, help="把狀態寫到這個檔（給中繼程式送上網站；預設不寫）"
    )
    admin = sub.add_parser("admin", help="開本機後台：用瀏覽器改設定、開演練（只聽 127.0.0.1）")
    admin.add_argument("--config-dir", type=Path, required=True, help="設定檔的資料夾")
    admin.add_argument("--data-dir", type=Path, required=True, help="演練的紀錄放哪（絕對路徑）")
    admin.add_argument("--ticks-dir", type=Path, help="期交所逐筆檔的資料夾（演練拿價格）")
    admin.add_argument(
        "--recorded-dir", type=Path, help="富邦即時錄的逐筆匯出檔的資料夾（演練優先用這裡的）"
    )
    admin.add_argument("--env-file", type=Path, help="交給中繼程式的 .env（後台自己不讀）")
    admin.add_argument(
        "--ms-repo", type=Path, help="網友原版 Momentum_Scalping 的資料夾（啟動交易程式要用）"
    )
    admin.add_argument(
        "--bell-port",
        type=bell_port_arg,
        action="append",
        default=[],
        metavar="環境變數名=埠",
        help="指令中繼聽門鈴時，這個資料庫改連哪個埠（例：TWQUANT_SUPABASE_DSN=5432）；可以給好幾個",
    )
    admin.add_argument(
        "--remote-dsn-env",
        choices=REMOTE_DSN_ENVS,
        help="讓網站可以啟動／結束交易程式：後台的遙控中繼連哪個資料庫（要跟 --remote-config 一起給）",
    )
    admin.add_argument(
        "--remote-config", help="網站只能啟動這一份設定（--config-dir 裡的檔名，例：tmf_sim.toml）"
    )
    admin.add_argument("--port", type=int, default=8765)
    admin.add_argument("--no-open", action="store_true", help="不要自動打開瀏覽器")
    quote = sub.add_parser(
        "yuanta-ticks",
        help="元大行情：登入行情主機、訂閱近月，把逐筆寫成檔（只收行情；要 32 位元的 Python）",
    )
    quote.add_argument("--config", type=Path, required=True)
    quote.add_argument("--out", type=Path, required=True, help="逐筆檔寫到哪（絕對路徑；接在後面）")
    quote.add_argument("--env-file", type=Path, help="從這個 .env 讀元大的登入資訊")
    quote.add_argument("--seconds", type=float, help="只跑這麼久（試的時候用）")
    account = sub.add_parser(
        "account", help="元大帳戶的餘額：定時登入查權益數與未平倉，寫成檔案（只查詢，不下單）"
    )
    account.add_argument("--config", type=Path, required=True)
    account.add_argument("--out", type=Path, required=True, help="account.json 寫到哪（絕對路徑）")
    account.add_argument("--env-file", type=Path, help="從這個 .env 讀元大的登入資訊")
    account.add_argument("--once", action="store_true", help="只查一次就結束")
    yuanta = sub.add_parser(
        "yuanta-verify",
        help="元大驗證：在正式帳戶掛 1 口很遠的買進限價單、收回報、刪掉（會送出真的委託，請自己執行）",
    )
    yuanta.add_argument("--config", type=Path)
    yuanta.add_argument("--env-file", type=Path, help="從這個 .env 讀元大的登入資訊")
    yuanta.add_argument(
        "--agent-dir", type=Path, help="agent 的資料夾（每天一個資料夾，裡面有富邦錄的行情檔）"
    )
    yuanta.add_argument("--account", help="期貨帳號不只一個時，要用的那個的末幾碼")
    yuanta.add_argument("--log", type=Path, help="畫面上講的話也記到這個檔（絕對路徑）")
    yuanta.add_argument(
        "--component-only", action="store_true", help="只檢查元件能不能建立，不連線、不登入"
    )
    verify = sub.add_parser("verify-journal", help="驗證事件日誌的雜湊鏈")
    verify.add_argument("journal", type=Path)
    test = sub.add_parser("notify-test", help="送一則測試通知到手機（要連網，請自己執行）")
    test.add_argument("--level", choices=["info", "warn", "act"], default="info", help="哪一級")
    test.add_argument(
        "--channel", choices=["telegram", "push"], default="telegram", help="送到哪個管道"
    )
    test.add_argument("--push-subs", type=Path, help="--channel push 用的訂閱檔")
    setup = sub.add_parser("notify-setup", help="請機器人在 Telegram 裡告訴你收件代號")
    for command in (replay, test, setup):
        command.add_argument(
            "--env-file", type=Path, help="環境變數沒設時，從這個 .env 讀通知的金鑰與收件代號"
        )
    for command in (test, setup):
        command.add_argument("--config", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.command == "check-config":
        cfg = load_config(args.config)
        print(
            f"設定沒問題：{cfg.mode}、{cfg.contract.symbol}、部位 {cfg.risk.min_position}～{cfg.risk.max_position} 口"
        )
        return 0
    if args.command == "admin" and (args.remote_dsn_env is None) != (args.remote_config is None):
        parser.error("--remote-dsn-env 與 --remote-config 要一起給")
    if args.command == "admin":
        return run_admin(
            args.config_dir,
            args.data_dir,
            args.ticks_dir,
            args.env_file,
            args.port,
            not args.no_open,
            args.recorded_dir,
            args.ms_repo,
            bell_ports=dict(args.bell_port),
            remote=None
            if args.remote_dsn_env is None
            else (args.remote_dsn_env, args.remote_config),
        )
    if args.command == "run":
        return run_trade(
            args.config,
            args.dir,
            args.strategy,
            ms_repo=args.ms_repo,
            ticks_file=args.ticks_file,
            play=args.play,
            day=args.day,
            start=args.start,
            speed=args.speed,
            status=args.status,
            notify=args.notify,
            env_file=args.env_file,
            notify_log=args.notify_log,
            push_subs=args.push_subs,
            release_stop=args.release_stop,
            agent=args.agent,
        )
    if args.command == "agent":
        return run_agent(
            args.config,
            args.dir,
            args.strategy,
            args.ms_repo,
            args.dsn_env,
            args.ticks_dsn_env,
            args.env_file,
            args.bell_port,
            args.notify,
        )
    if args.command == "launch":
        return run_launch(args.file)
    if args.command == "watchdog":
        run_watchdog(
            args.config,
            args.dir,
            args.ticks_file,
            args.status,
            args.notify,
            args.env_file,
            args.notify_log,
            args.control_dir,
            args.account_out,
        )
        return 0
    if args.command == "ticks":
        run_ticks(
            args.config,
            args.out,
            args.dsn_env,
            args.env_file,
            args.day,
            args.symbol,
            args.poll,
            args.once,
        )
        return 0
    if args.command == "drill":
        return run_drill(
            args.config,
            args.ticks,
            args.day,
            args.start,
            args.dir,
            args.minutes,
            args.speed,
            args.status,
            args.feed,
        )
    if args.command == "relay":
        if args.bell_port is not None and not args.bell:
            parser.error("--bell-port 要跟 --bell 一起用")
        run_relay(
            args.config,
            args.dir,
            args.consumer,
            args.status,
            args.dsn_env,
            args.env_file,
            args.once,
            bell=args.bell,
            bell_port=args.bell_port,
            bus=args.bus,
            account=args.account,
            publish_settings=args.publish_settings,
        )
        return 0
    if args.command == "yuanta-ticks":
        return run_yuanta_ticks(args.config, args.out, args.env_file, args.seconds)
    if args.command == "account":
        return run_account(args.config, args.out, args.env_file, args.once)
    if args.command == "yuanta-verify":
        try:
            return run_yuanta_verify(
                args.config,
                args.env_file,
                args.agent_dir,
                args.account,
                args.log,
                args.component_only,
            )
        except (ConfigError, YuantaLinkError) as exc:
            print(f"不能跑：{exc}")
            return 2
    if args.command == "verify-journal":
        records = read_journal(args.journal)
        print(f"日誌沒問題：{len(records)} 筆")
        return 0
    if args.command in ("notify-test", "notify-setup"):
        # 這兩個是使用者自己動手跑的：設定沒弄好時講人話，不丟一長串錯誤
        try:
            if args.command == "notify-test":
                return run_notify_test(
                    args.config, args.env_file, args.level, args.channel, args.push_subs
                )
            return run_notify_setup(args.config, args.env_file)
        except ConfigError as exc:
            print(f"設定還沒好：{exc}")
            return 2
    summary = run_replay(
        args.config,
        args.ticks,
        args.day,
        args.strategy,
        args.journal,
        args.ms_repo,
        args.status_out,
        args.notify,
        args.env_file,
        args.notify_log,
        args.push_subs,
        feed=args.feed,
    )
    for key, value in summary.items():
        print(f"{key}: {value}")
    return 0
