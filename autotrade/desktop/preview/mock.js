// 只給「在瀏覽器裡預覽畫面」用，不會被打包進桌面程式（打包只收 ui/）。
// 假裝自己是桌面程式的背景那一半：給畫面一包跟真的一樣形狀的東西（core/src/view.rs 的 Snapshot）。
// 網址後面加 ?case=off、?case=halted、?case=blocked、?case=empty 可以看其他情況。

(function () {
  "use strict";

  const lamp = (tone, label, detail) => ({ tone, label, detail });
  const line = (time, source, text, kind = "normal", repeats = 1) => ({
    date: "2026-12-03",
    time,
    source,
    text,
    kind,
    repeats,
    record_check: text.startsWith("※"),
  });

  const checksGood = [
    { id: "agent", level: "ok", title: "交易程式", detail: "已安裝（C:\\Users\\you\\AppData\\Local\\Programs\\twquant-agent\\twquant-agent.exe）。" },
    { id: "launch", level: "ok", title: "啟動設定檔", detail: "讀得到（C:\\Users\\you\\AppData\\Local\\Programs\\twquant-agent\\launch.toml）。" },
    { id: "data", level: "ok", title: "紀錄資料夾", detail: "D:\\project\\twquant\\data\\autotrade\\agent" },
    { id: "session", level: "ok", title: "現在是不是交易時間", detail: "盤中（08:45 開盤，13:45 收盤）。" },
    { id: "db", level: "ok", title: "本機資料庫", detail: "連得到（127.0.0.1:5433）。" },
    { id: "recorder", level: "ok", title: "行情有沒有在錄", detail: "有，3 秒前還在寫。" },
    { id: "autostart", level: "ok", title: "開機自動啟動", detail: "已經打開。" },
  ];

  const log = [
    line("08:40:02", "", "開 ticks"),
    line("08:40:02", "", "開 relay"),
    line("08:40:02", "", "開 watchdog"),
    line("08:40:03", "", "開 run"),
    line("08:40:04", "run", "模擬交易程式開始：TMF、策略 momentum、2026-12-03（08:45～13:45）。會聽遠端緊急停止。今天從待命開始：要按「啟動」才會交易。"),
    line("08:47:00", "ticks", "※ 今天的行情檢查過了：08:45:00～08:47:00 共 3385 筆，沒有發現漏錄。", "check"),
    line("09:38:40", "run", "收到遠端啟動：開始自動交易", "remote"),
    line("09:44:57", "run", "S000001 BUY 1 口 MOMENTUM/INITIAL_BREAKOUT 結構停損 41510.4"),
    line("09:44:58", "run", "S000001 BUY 1 口 41798.0"),
    line("09:49:02", "run", "S000002 SELL 1 口 41765.0"),
    line("10:01:58", "run", "S000003 BUY 1 口 41924.0"),
    line("10:02:10", "watchdog", "看門程式：讀不到自己的指令檔（遠端停止的備援暫時沒有）：指令檔已經 10 秒沒更新（中繼程式沒在跑？）", "warn", 3),
    line("10:02:40", "watchdog", "看門程式：指令檔恢復可以讀"),
    line("10:05:00", "run", "S000004 SELL 1 口 41964.0"),
    line("10:11:30", "desktop", "交易程式自己結束了（結束碼 1），2 秒後重開。", "trouble"),
    line("10:11:32", "desktop", "交易程式開起來了。"),
  ];

  const day = {
    lamp: lamp("ok", "運作中", "有訊號就會進場"),
    day: "2026-12-03",
    mode: "模擬",
    symbol: "TMF",
    strategy: "動能順勢",
    closed: false,
    position: 1,
    position_text: "多 1 口，均價 41924",
    last_price: 41951,
    last_time: "10:12:44",
    day_pnl_twd: -130,
    realized_twd: -400,
    open_pnl_twd: 270,
    costs_twd: 148,
    entries: 2,
    max_entries: 6,
    remote_ok: true,
    fills: [
      { time: "09:44:58", side: "買", qty: 1, price: 41798, pnl_twd: 0 },
      { time: "09:49:02", side: "賣", qty: 1, price: 41765, pnl_twd: -400 },
      { time: "10:01:58", side: "買", qty: 1, price: 41924, pnl_twd: 0 },
    ],
    events: [
      { time: "09:38:40", label: "遠端操作", text: "收到遠端啟動：開始自動交易", serious: true },
      { time: "10:02:10", label: "遠端連線", text: "指令這條路暫時不通，10 秒後恢復", serious: false },
    ],
  };

  const base = {
    clock: "10:12:45",
    today: "2026-12-03",
    lamp: day.lamp,
    agent: {
      state: "running",
      lamp: lamp("ok", "在跑", "已經跑了 1 分鐘"),
      can_start: false,
      can_stop: true,
      pid: 23560,
      ours: true,
    },
    heartbeat: lamp("ok", "正常", "2 秒前還在回應。"),
    day,
    day_note: "",
    checks: checksGood,
    record: log.filter((item) => item.record_check),
    log,
    console_tail: [],
    autostart: true,
    data_dir: "D:\\project\\twquant\\data\\autotrade\\agent",
    website_url: "",
    product: "Micro",
    product_label: "微台",
    version: "0.1.0",
  };

  const cases = {
    running: base,
    off: {
      ...base,
      lamp: lamp("warn", "交易程式沒有在跑", "沒開的時候不會接指令，行情也沒有人接。"),
      agent: {
        state: "off",
        lamp: lamp("warn", "沒有在跑", "沒開的時候不會接指令，行情也沒有人接。"),
        can_start: true,
        can_stop: false,
        pid: null,
        ours: false,
      },
      heartbeat: lamp("off", "沒有心跳", "交易程式沒有在跑。"),
      checks: checksGood.map((check) =>
        check.id === "recorder"
          ? { ...check, level: "bad", detail: "現在是盤中，但是行情檔已經 4 分鐘沒有新的資料：這段時間的行情沒有錄到。" }
          : check.id === "db"
            ? { ...check, level: "bad", detail: "連不到 127.0.0.1:5433。請打開 Docker Desktop，等它跑起來（這個程式不會自己去開）。" }
            : check,
      ),
      autostart: false,
    },
    halted: {
      ...base,
      lamp: lamp("bad", "停手", "緊急停止，要人工解除"),
      day: { ...day, lamp: lamp("bad", "停手", "緊急停止，要人工解除"), position: 0, position_text: "沒有部位", day_pnl_twd: 2350, realized_twd: 2350, open_pnl_twd: 0 },
    },
    blocked: {
      ...base,
      lamp: lamp("warn", "交易程式沒有在跑", "找不到交易程式。請先執行交易程式的安裝檔。"),
      agent: {
        state: "blocked",
        lamp: lamp("bad", "開不起來", "找不到交易程式（C:\\Users\\you\\AppData\\Local\\Programs\\twquant-agent\\twquant-agent.exe）。請先執行交易程式的安裝檔。"),
        can_start: false,
        can_stop: false,
        pid: null,
        ours: false,
      },
      heartbeat: lamp("off", "沒有心跳", "交易程式沒有在跑。"),
      day: null,
      day_note: "還不知道紀錄資料夾在哪，所以讀不到今天的狀態。",
      checks: [
        { id: "agent", level: "bad", title: "交易程式", detail: "還沒安裝。請先執行交易程式的安裝檔（twquant-agent-setup.exe）。" },
        { id: "db", level: "info", title: "本機資料庫", detail: "正在檢查…" },
      ],
      record: [],
      log: [],
      console_tail: ["Traceback (most recent call last):", "  File \"entry.py\", line 12, in <module>", "FileNotFoundError: launch.toml"],
      autostart: null,
      data_dir: "",
    },
    empty: {
      ...base,
      lamp: lamp("off", "今天還沒有狀態", "開盤後才有。"),
      heartbeat: lamp("standby", "還沒有心跳", "交易的那一半每天半夜過後才開，剛開起來也要等幾秒。"),
      day: null,
      day_note: "今天還沒有狀態（開盤後才有）。",
      record: [],
    },
  };

  const picked = new URLSearchParams(location.search).get("case") || "running";
  let current = cases[picked] || base;
  const listeners = {};
  const said = [];

  window.__PREVIEW__ = { said, emit: (name, payload) => (listeners[name] || []).forEach((fn) => fn({ payload })) };
  window.__TAURI__ = {
    core: {
      invoke: async (name, args) => {
        said.push([name, args || null]);
        if (name === "get_snapshot") return current;
        if (name === "set_product") {
          current = { ...current, product_label: args.product, product: args.product === "小台" ? "Mini" : "Micro" };
          return args.product;
        }
        if (name === "set_autostart") {
          current = { ...current, autostart: args.on };
          return args.on;
        }
        return null;
      },
    },
    event: {
      listen: async (name, fn) => {
        (listeners[name] = listeners[name] || []).push(fn);
        return () => {};
      },
    },
  };
})();
