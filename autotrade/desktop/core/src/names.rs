//! 跟 Python 那一半約好的檔名與記號。這些不是可以調的參數：改了任何一個，兩邊就對不起來。
//! `tests/guard.rs` 會去讀 Python 的原始碼，確認這裡寫的跟那邊一字不差。

/// agent 自己的紀錄（`autotrade/cli.py` 的 `AGENT_LOG`），在紀錄資料夾的最上層，不分日。
pub const AGENT_LOG: &str = "agent.log";
/// 給網站的狀態檔（`autotrade/jobs.py` 的 `STATUS_NAME`），在每天的資料夾裡。
pub const STATUS_NAME: &str = "status.json";
/// 元大帳戶的餘額（`autotrade/account.py` 的 `ACCOUNT_NAME`），在每天的資料夾裡；agent 設定檔有 `[account]` 才有。
pub const ACCOUNT_NAME: &str = "account.json";
/// 行情中繼寫的逐筆檔（`autotrade/jobs.py` 的 `TICKS_NAME`）。
pub const TICKS_NAME: &str = "ticks.csv";
/// 交易程式的心跳檔（`autotrade/control.py` 的 `HEARTBEAT_NAME`）：每讀一次指令檔就碰一下。
pub const HEARTBEAT_NAME: &str = "engine.seen";
/// 指令中繼寫的指令檔（`autotrade/control.py` 的 `INBOX_NAME`）：每一輪都重寫。
pub const INBOX_NAME: &str = "commands.json";
/// 看門程式自己的資料夾（`autotrade/agent.py` 的 `WATCHDOG_DIR`），裡面有它自己的心跳檔與指令檔。
pub const WATCHDOG_DIR: &str = "watchdog";
/// 帶這個記號的那一行是漏錄檢查（`autotrade/jobs.py` 的 `HEADLINE`）。
pub const HEADLINE: &str = "※";
/// 有問題的那幾行開頭的記號（`autotrade/tickrelay.py` 的漏錄檢查）。
pub const WARN_MARK: &str = "⚠";
/// agent 裡某一支程序自己結束時印的字（`autotrade/agent.py` 的 `Supervisor._ended`）。
pub const TROUBLE_MARKS: [&str; 2] = ["自己結束了", "今天不再重開"];
/// 交易程式收到遠端操作時印的字（`autotrade/engine.py`、`runner.py`）。
pub const REMOTE_MARK: &str = "收到遠端";
/// 安裝好的 exe 要帶的指令（`autotrade/cli.py` 的 `launch`）：照旁邊的 `launch.toml` 開常駐的 agent。
pub const LAUNCH_COMMAND: &str = "launch";
/// 指明照哪一份啟動設定檔開（`autotrade/cli.py` 的 `launch --file`）：選了小台時用桌面程式產生的那一份。
pub const LAUNCH_FILE_FLAG: &str = "--file";
