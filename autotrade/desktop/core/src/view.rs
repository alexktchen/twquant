//! 畫面要的東西長什麼樣，以及去哪裡找交易程式的檔案。
//!
//! 讀檔一律用標準函式庫預設的開法：Windows 上那是「別人可以同時讀、寫、換掉」，
//! 所以這裡讀 `status.json` 的時候，交易程式照樣可以把它換成新的（Python 那邊自己讀就會擋到，見 `runner._write_status`）。

use crate::account::AccountView;
use std::fs;
use std::io;
use std::path::{Path, PathBuf};

use serde::Serialize;

use crate::clock::{age_text, span_text, unix_of};
use crate::logtail::Line;
use crate::names::{HEARTBEAT_NAME, INBOX_NAME, STATUS_NAME, WATCHDOG_DIR};
use crate::preflight::Check;
use crate::product::Product;
use crate::settings::{read_launch, read_session, Launch, Session, Settings};
use crate::status::{day_view, DayView, Lamp, Tone};
use crate::supervise::Phase;

/// 交易程式裝在哪、它的兩個設定檔讀出了什麼。
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Located {
    pub exe: PathBuf,
    pub exe_found: bool,
    pub launch_file: PathBuf,
    pub launch: Result<Launch, String>,
    pub session: Result<Session, String>,
}

impl Located {
    /// 現在能不能把交易程式開起來；不行的話是白話的原因。
    pub fn ready(&self) -> Result<(), String> {
        if !self.exe_found {
            return Err(format!(
                "找不到交易程式（{}）。請先執行交易程式的安裝檔。",
                self.exe.display()
            ));
        }
        match &self.launch {
            Ok(_) => Ok(()),
            Err(error) => Err(format!(
                "啟動設定檔 {} 有問題：{error}",
                self.launch_file.display()
            )),
        }
    }

    /// 紀錄資料夾（讀不到啟動設定檔時不知道）。
    pub fn data_dir(&self) -> Option<&Path> {
        self.launch
            .as_ref()
            .ok()
            .map(|launch| launch.data_dir.as_path())
    }
}

/// 去看交易程式裝好了沒、讀它的 `launch.toml` 與交易設定檔的開收盤時間。
pub fn locate(settings: &Settings, local_app_data: Option<&Path>) -> Located {
    let dir = match settings.agent_dir(local_app_data) {
        Ok(dir) => dir,
        Err(error) => {
            return Located {
                exe: PathBuf::from(&settings.agent_exe),
                exe_found: false,
                launch_file: PathBuf::from(&settings.launch_file),
                launch: Err(error.clone()),
                session: Err(error),
            };
        }
    };
    let exe = dir.join(&settings.agent_exe);
    let launch_file = dir.join(&settings.launch_file);
    let launch = fs::read_to_string(&launch_file)
        .map_err(|e| format!("讀不到（{e}）"))
        .and_then(|text| read_launch(&text, &dir));
    let session = match &launch {
        Ok(found) => fs::read_to_string(&found.config)
            .map_err(|e| format!("讀不到交易設定檔 {}（{e}）", found.config.display()))
            .and_then(|text| {
                read_session(&text)
                    .map_err(|e| format!("交易設定檔 {}：{e}", found.config.display()))
            }),
        Err(_) => Err("要先讀得到啟動設定檔，才知道交易設定檔在哪".to_string()),
    };
    Located {
        exe_found: exe.is_file(),
        exe,
        launch_file,
        launch,
        session,
    }
}

/// 檔案多久沒被改過（秒）；檔案不在是 None。
pub fn file_age_s(path: &Path, now: i64) -> Option<i64> {
    let modified = fs::metadata(path).and_then(|meta| meta.modified()).ok()?;
    Some((now - unix_of(modified)).max(0))
}

/// 這幾天的資料夾裡，「有人在跑」的跡象最近一次是多久以前：交易程式與看門程式的心跳檔、兩支指令中繼寫的指令檔。
/// 半夜換日時 agent 會把程序全部收掉再開，新一天的檔要過幾秒才有，所以昨天的也看。
pub fn activity_age_s(data_dir: &Path, days: &[&str], now: i64) -> Option<i64> {
    let mut best: Option<i64> = None;
    for day in days {
        let folder = data_dir.join(day);
        let watchdog = folder.join(WATCHDOG_DIR);
        for path in [
            folder.join(HEARTBEAT_NAME),
            folder.join(INBOX_NAME),
            watchdog.join(HEARTBEAT_NAME),
            watchdog.join(INBOX_NAME),
        ] {
            if let Some(age) = file_age_s(&path, now) {
                best = Some(best.map_or(age, |old| old.min(age)));
            }
        }
    }
    best
}

/// 今天的狀態檔讀出來的結果。
#[derive(Clone, Debug, PartialEq)]
pub enum DayState {
    /// 還沒有狀態檔（開盤前、休市日）
    Missing,
    Loaded(Box<DayView>),
    /// 有檔但讀不懂
    Broken(String),
}

/// 讀某一天資料夾的 `status.json`。
pub fn read_day(day_dir: &Path) -> DayState {
    match fs::read_to_string(day_dir.join(STATUS_NAME)) {
        Ok(text) => match day_view(&text) {
            Ok(view) => DayState::Loaded(Box::new(view)),
            Err(error) => DayState::Broken(error),
        },
        Err(e) if e.kind() == io::ErrorKind::NotFound => DayState::Missing,
        Err(e) => DayState::Broken(format!("狀態檔讀不到：{e}")),
    }
}

/// 一個文字檔的最後幾行（交易程式開不起來時，看它最後印了什麼）。檔案不在就是沒有。
pub fn last_lines(path: &Path, keep: usize) -> Vec<String> {
    let Ok(bytes) = fs::read(path) else {
        return Vec::new();
    };
    let text = String::from_utf8_lossy(&bytes);
    let lines: Vec<&str> = text
        .lines()
        .filter(|line| !line.trim().is_empty())
        .collect();
    let skip = lines.len().saturating_sub(keep);
    lines[skip..].iter().map(|line| line.to_string()).collect()
}

/// 交易程式這支程序現在怎樣、哪顆按鈕可以按。
#[derive(Serialize, Clone, Debug, PartialEq, Eq)]
pub struct AgentView {
    /// off、blocked、waiting、running、stopping
    pub state: String,
    pub lamp: Lamp,
    pub can_start: bool,
    pub can_stop: bool,
    pub pid: Option<u32>,
    pub ours: bool,
}

/// 把顧程序的那個狀態機現在的步驟寫成畫面上的字。
pub fn agent_view(phase: &Phase, now: i64) -> AgentView {
    let view = |state: &str, lamp: Lamp, can_start: bool, can_stop: bool| AgentView {
        state: state.to_string(),
        lamp,
        can_start,
        can_stop,
        pid: None,
        ours: false,
    };
    match phase {
        Phase::Off => view(
            "off",
            Lamp::new(
                Tone::Warn,
                "沒有在跑",
                "沒開的時候不會接指令，行情也沒有人接。",
            ),
            true,
            false,
        ),
        Phase::Blocked { reason } => view(
            "blocked",
            Lamp::new(Tone::Bad, "開不起來", reason),
            false,
            false,
        ),
        Phase::Waiting { until } => view(
            "waiting",
            Lamp::new(
                Tone::Warn,
                "等一下重開",
                &format!("剛剛結束了，{}後重開。", span_text(until - now)),
            ),
            true,
            true,
        ),
        Phase::Running { pid, since, ours } => {
            let span = span_text(now - since);
            let detail = if *ours {
                format!("已經跑了 {span}")
            } else {
                format!("不是這個程式開的，接手顯示（{span}前發現它在跑）")
            };
            AgentView {
                pid: *pid,
                ours: *ours,
                ..view(
                    "running",
                    Lamp::new(Tone::Ok, "在跑", &detail),
                    false,
                    pid.is_some(),
                )
            }
        }
        Phase::Stopping { pid, forced, .. } => AgentView {
            pid: Some(*pid),
            ..view(
                "stopping",
                Lamp::new(
                    Tone::Warn,
                    "正在關",
                    if *forced {
                        "它沒有自己結束，已經強制結束，等它消失。"
                    } else {
                        "等它自己收尾（最多十幾秒）。"
                    },
                ),
                false,
                false,
            )
        },
    }
}

/// 心跳那一格：交易程式每幾秒會碰一下心跳檔。
pub fn heartbeat_lamp(agent_running: bool, age_s: Option<i64>, stale_s: i64) -> Lamp {
    if !agent_running {
        return Lamp::new(Tone::Off, "沒有心跳", "交易程式沒有在跑。");
    }
    match age_s {
        None => Lamp::new(
            Tone::Standby,
            "還沒有心跳",
            "交易的那一半每天半夜過後才開，剛開起來也要等幾秒。",
        ),
        Some(age) if age <= stale_s => {
            Lamp::new(Tone::Ok, "正常", &format!("{}還在回應。", age_text(age)))
        }
        Some(age) => Lamp::new(
            Tone::Warn,
            "太久沒更新",
            &format!("最後一次是 {}，交易程式可能卡住了。", age_text(age)),
        ),
    }
}

/// 整體的燈（AC9）：系統匣圖示與視窗最上面那一顆。
pub fn overall(agent: &AgentView, heartbeat: &Lamp, day: &DayState) -> Lamp {
    if agent.state != "running" {
        return Lamp::new(Tone::Warn, "交易程式沒有在跑", &agent.lamp.detail);
    }
    if heartbeat.tone == Tone::Warn {
        return Lamp::new(Tone::Warn, "心跳太久沒更新", &heartbeat.detail);
    }
    match day {
        DayState::Loaded(view) => view.lamp.clone(),
        DayState::Missing => Lamp::new(Tone::Off, "今天還沒有狀態", "開盤後才有。"),
        DayState::Broken(error) => Lamp::new(Tone::Warn, "狀態檔讀不懂", error),
    }
}

/// 每一輪送給畫面的整包東西。
#[derive(Serialize, Clone, Debug, PartialEq)]
pub struct Snapshot {
    /// 台北時間 `21:20:58`
    pub clock: String,
    /// 台北日期 `2026-12-03`
    pub today: String,
    pub lamp: Lamp,
    pub agent: AgentView,
    pub heartbeat: Lamp,
    pub day: Option<DayView>,
    /// 沒有 `day` 的時候，為什麼沒有
    pub day_note: String,
    /// 元大帳戶的餘額（A-026）；agent 沒在查就是 None
    pub account: Option<AccountView>,
    pub checks: Vec<Check>,
    /// 今天的漏錄檢查
    pub record: Vec<Line>,
    pub log: Vec<Line>,
    /// 交易程式開不起來時，它最後印的幾行
    pub console_tail: Vec<String>,
    pub autostart: Option<bool>,
    pub data_dir: String,
    pub website_url: String,
    /// 現在選的交易商品（AC15）
    pub product: Product,
    /// 同上，畫面上的名字（微台／小台）
    pub product_label: String,
    /// 真單送出有沒有打開（AC17）：啟動設定檔有 live_config
    pub live_trading: bool,
    /// 交易設定檔裡的每日虧損上限（元，AC16）；沒設是 None
    pub loss_limit: Option<f64>,
    /// 沒設的時候輸入框先填的數字
    pub loss_limit_default: i64,
    /// 讀不到交易設定檔時的原因
    pub loss_limit_error: Option<String>,
    pub version: String,
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::status::tests::REAL;

    fn running() -> AgentView {
        agent_view(
            &Phase::Running {
                pid: Some(7),
                since: 100,
                ours: true,
            },
            160,
        )
    }

    fn fine_heartbeat() -> Lamp {
        heartbeat_lamp(true, Some(2), 60)
    }

    #[test]
    fn test_ac9_agent_not_running_is_yellow_whatever_the_status_file_says() {
        let day = DayState::Loaded(Box::new(day_view(REAL).unwrap()));
        for phase in [
            Phase::Off,
            Phase::Blocked {
                reason: "找不到".into(),
            },
            Phase::Waiting { until: 200 },
            Phase::Stopping {
                pid: 7,
                since: 150,
                forced: false,
            },
        ] {
            let agent = agent_view(&phase, 160);
            let lamp = overall(&agent, &heartbeat_lamp(false, None, 60), &day);
            assert_eq!(
                (lamp.tone, lamp.label.as_str()),
                (Tone::Warn, "交易程式沒有在跑"),
                "{phase:?}"
            );
        }
    }

    #[test]
    fn test_ac9_stale_heartbeat_is_yellow() {
        let day = DayState::Loaded(Box::new(day_view(REAL).unwrap()));
        let lamp = overall(&running(), &heartbeat_lamp(true, Some(61), 60), &day);
        assert_eq!(
            (lamp.tone, lamp.label.as_str()),
            (Tone::Warn, "心跳太久沒更新")
        );
        // 剛好在門檻上還算正常
        assert_eq!(heartbeat_lamp(true, Some(60), 60).tone, Tone::Ok);
        // 交易的那一半還沒開（半夜剛換日）不算出事
        let lamp = overall(
            &running(),
            &heartbeat_lamp(true, None, 60),
            &DayState::Missing,
        );
        assert_eq!(lamp.tone, Tone::Off);
    }

    #[test]
    fn test_ac9_otherwise_the_colour_follows_todays_state() {
        use crate::status::tests::with;
        use serde_json::json;
        let cases = [
            (
                with(&[("state", json!("halted")), ("halt", json!("kill"))]),
                Tone::Bad,
            ),
            (
                with(&[("status", json!("live")), ("armed", json!(true))]),
                Tone::Ok,
            ),
            (
                with(&[("status", json!("live")), ("armed", json!(false))]),
                Tone::Standby,
            ),
            (REAL.to_string(), Tone::Off),
        ];
        for (text, tone) in cases {
            let day = DayState::Loaded(Box::new(day_view(&text).unwrap()));
            assert_eq!(overall(&running(), &fine_heartbeat(), &day).tone, tone);
        }
        let broken = overall(
            &running(),
            &fine_heartbeat(),
            &DayState::Broken("讀不懂".into()),
        );
        assert_eq!(broken.tone, Tone::Warn);
    }

    #[test]
    fn test_ac7_buttons_follow_the_process_state() {
        let off = agent_view(&Phase::Off, 0);
        assert!(off.can_start && !off.can_stop);
        let on = running();
        assert!(!on.can_start && on.can_stop);
        assert!(on.lamp.detail.contains("1 分鐘"), "{}", on.lamp.detail);
        // 只從心跳檔知道的那一種：不能從這裡關
        let unknown = agent_view(
            &Phase::Running {
                pid: None,
                since: 100,
                ours: false,
            },
            160,
        );
        assert!(!unknown.can_stop);
        assert!(unknown.lamp.detail.contains("不是這個程式開的"));
        let stopping = agent_view(
            &Phase::Stopping {
                pid: 7,
                since: 150,
                forced: true,
            },
            160,
        );
        assert!(!stopping.can_start && !stopping.can_stop);
    }

    #[test]
    fn test_ac5_activity_is_the_freshest_of_heartbeats_and_command_files() {
        let base = std::env::temp_dir().join(format!("shell-core-view-{}", std::process::id()));
        let _ = fs::remove_dir_all(&base);
        let now = crate::clock::unix_now();
        assert_eq!(
            activity_age_s(&base, &["2026-12-03", "2026-12-02"], now),
            None
        );
        // 只有昨天資料夾裡看門程式的指令檔（半夜剛換日的樣子）
        let watchdog = base.join("2026-12-02").join(WATCHDOG_DIR);
        fs::create_dir_all(&watchdog).unwrap();
        fs::write(watchdog.join(INBOX_NAME), "{}").unwrap();
        let age = activity_age_s(&base, &["2026-12-03", "2026-12-02"], now + 5).unwrap();
        assert!((4..=7).contains(&age), "{age}");
        assert_eq!(activity_age_s(&base, &["2026-12-03"], now), None);
        let _ = fs::remove_dir_all(&base);
    }

    #[test]
    fn test_ac6_last_lines_of_a_missing_file_is_empty_not_an_error() {
        let base = std::env::temp_dir().join(format!("shell-core-lines-{}", std::process::id()));
        fs::create_dir_all(&base).unwrap();
        assert!(last_lines(&base.join("nope.log"), 5).is_empty());
        fs::write(base.join("console.log"), "一\n\n二\n三\n").unwrap();
        assert_eq!(last_lines(&base.join("console.log"), 2), vec!["二", "三"]);
        let _ = fs::remove_dir_all(&base);
    }
}
