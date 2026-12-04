//! 設定（AC1）：預設值在 `defaults.toml`，使用者的設定檔只蓋掉有寫的項目；
//! 另外讀交易程式那邊的兩個檔——`launch.toml`（紀錄放哪、交易設定檔在哪）與交易設定檔的 `[session]`。

use std::path::{Path, PathBuf};

use serde::Deserialize;

use crate::clock::parse_hms;
use crate::product::Product;

/// 編進程式裡的預設值（repo 裡的 `desktop/defaults.toml`）。
pub const DEFAULTS_TOML: &str = include_str!("../../defaults.toml");

/// 桌面程式自己的設定。每一項的意思寫在 `defaults.toml`。
#[derive(Clone, Debug, PartialEq, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Settings {
    pub agent_dir: String,
    pub agent_dir_under_local_appdata: String,
    pub agent_exe: String,
    pub launch_file: String,
    pub tick_ms: u64,
    pub restart_wait_s: i64,
    pub restart_wait_max_s: i64,
    pub steady_s: i64,
    pub stop_grace_s: i64,
    pub activity_fresh_s: i64,
    pub heartbeat_stale_s: i64,
    pub check_every_s: i64,
    pub db_host: String,
    pub db_port: u16,
    pub db_timeout_ms: u64,
    pub ticks_stale_s: i64,
    pub account_stale_s: i64,
    pub status_bad_reads: u32,
    pub log_first_read_bytes: u64,
    pub log_keep_lines: usize,
    pub record_keep_lines: usize,
    pub console_tail_lines: usize,
    pub toast_repeat_s: i64,
    pub autostart_default: bool,
    pub website_url: String,
    pub live_config_file: String,
    pub loss_limit_default_twd: i64,
    pub loss_limit_max_twd: i64,
    pub product_default: String,
    pub micro_symbol: String,
    pub mini_symbol: String,
    pub mini_point_value: f64,
    pub mini_commission_twd: f64,
    pub mini_launch_file: String,
    pub mini_config_file: String,
}

impl Settings {
    /// 預設值，加上使用者設定檔裡有寫的項目。寫了不認得的項目、型別不對、數字不合理都拒絕。
    pub fn load(user_text: Option<&str>) -> Result<Settings, String> {
        let mut table: toml::Table = DEFAULTS_TOML
            .parse()
            .map_err(|e| format!("內建的預設值格式不對：{e}"))?;
        if let Some(text) = user_text {
            let user: toml::Table = text.parse().map_err(|e| format!("設定檔的格式不對：{e}"))?;
            for (key, value) in user {
                if !table.contains_key(&key) {
                    return Err(format!("設定檔有不認得的項目：{key}"));
                }
                table.insert(key, value);
            }
        }
        let settings: Settings = toml::Value::Table(table)
            .try_into()
            .map_err(|e| format!("設定的內容不對：{e}"))?;
        settings.validate()?;
        Ok(settings)
    }

    fn validate(&self) -> Result<(), String> {
        let positive = [
            ("tick_ms", self.tick_ms as i64),
            ("restart_wait_s", self.restart_wait_s),
            ("restart_wait_max_s", self.restart_wait_max_s),
            ("steady_s", self.steady_s),
            ("stop_grace_s", self.stop_grace_s),
            ("activity_fresh_s", self.activity_fresh_s),
            ("heartbeat_stale_s", self.heartbeat_stale_s),
            ("check_every_s", self.check_every_s),
            ("db_timeout_ms", self.db_timeout_ms as i64),
            ("ticks_stale_s", self.ticks_stale_s),
            ("account_stale_s", self.account_stale_s),
            ("loss_limit_default_twd", self.loss_limit_default_twd),
            ("loss_limit_max_twd", self.loss_limit_max_twd),
            ("status_bad_reads", i64::from(self.status_bad_reads)),
            ("log_first_read_bytes", self.log_first_read_bytes as i64),
            ("log_keep_lines", self.log_keep_lines as i64),
            ("toast_repeat_s", self.toast_repeat_s),
        ];
        for (name, value) in positive {
            if value <= 0 {
                return Err(format!("設定 {name} 要大於 0，拿到 {value}"));
            }
        }
        if self.restart_wait_max_s < self.restart_wait_s {
            return Err(format!(
                "設定 restart_wait_max_s（{}）不能比 restart_wait_s（{}）小",
                self.restart_wait_max_s, self.restart_wait_s
            ));
        }
        for (name, value) in [
            ("agent_exe", &self.agent_exe),
            ("launch_file", &self.launch_file),
            ("live_config_file", &self.live_config_file),
            ("micro_symbol", &self.micro_symbol),
            ("mini_symbol", &self.mini_symbol),
            ("mini_launch_file", &self.mini_launch_file),
            ("mini_config_file", &self.mini_config_file),
        ] {
            if value.trim().is_empty() {
                return Err(format!("設定 {name} 不能是空白"));
            }
        }
        Product::from_label(&self.product_default)
            .map_err(|e| format!("設定 product_default：{e}"))?;
        if self.mini_point_value <= 0.0 || self.mini_commission_twd < 0.0 {
            return Err(format!(
                "設定 mini_point_value（{}）要大於 0、mini_commission_twd（{}）不能是負的",
                self.mini_point_value, self.mini_commission_twd
            ));
        }
        if self.mini_launch_file == self.launch_file {
            return Err(
                "設定 mini_launch_file 不能跟 launch_file 同名（會蓋掉使用者的啟動設定檔）"
                    .to_string(),
            );
        }
        Ok(())
    }

    /// 交易程式裝在哪個資料夾。沒指定就用 %LOCALAPPDATA% 底下的預設位置。
    pub fn agent_dir(&self, local_app_data: Option<&Path>) -> Result<PathBuf, String> {
        if !self.agent_dir.trim().is_empty() {
            return Ok(PathBuf::from(self.agent_dir.trim()));
        }
        match local_app_data {
            Some(base) => Ok(base.join(&self.agent_dir_under_local_appdata)),
            None => Err(
                "不知道交易程式裝在哪：這台電腦沒有 LOCALAPPDATA 這個環境變數，請在設定檔寫 agent_dir"
                    .to_string(),
            ),
        }
    }
}

/// `launch.toml` 裡桌面程式用得到的兩項（其他項是給交易程式自己的，這裡不讀也不檢查）。
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Launch {
    /// 紀錄放哪（底下每天一個資料夾，最上層有 agent.log）
    pub data_dir: PathBuf,
    /// 交易設定檔（用來讀開收盤時間）
    pub config: PathBuf,
    /// 真單的交易設定檔（`live_config`，A-009）；沒有就是 None。每日虧損上限要兩份一起改（AC16）
    pub live_config: Option<PathBuf>,
}

/// 讀 `launch.toml` 的內容。相對路徑相對於那個檔所在的資料夾（跟 Python 那邊的 `read_launch` 一樣）。
pub fn read_launch(text: &str, file_dir: &Path) -> Result<Launch, String> {
    let table: toml::Table = text.parse().map_err(|e| format!("格式不對：{e}"))?;
    let path_of = |key: &str| -> Result<PathBuf, String> {
        match table.get(key).and_then(toml::Value::as_str) {
            Some(value) if !value.trim().is_empty() => {
                let path = PathBuf::from(value.trim());
                Ok(if path.is_absolute() {
                    path
                } else {
                    file_dir.join(path)
                })
            }
            _ => Err(format!("少了 {key}（要是一段文字）")),
        }
    };
    Ok(Launch {
        data_dir: path_of("dir")?,
        config: path_of("config")?,
        live_config: match table.get("live_config") {
            None => None,
            Some(_) => Some(path_of("live_config")?),
        },
    })
}

/// 盤的起訖（一天裡的第幾秒）。
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Session {
    pub start_s: u32,
    pub end_s: u32,
}

/// 從交易設定檔讀 `[session]` 的 start、end。
pub fn read_session(config_text: &str) -> Result<Session, String> {
    let table: toml::Table = config_text.parse().map_err(|e| format!("格式不對：{e}"))?;
    let session = table
        .get("session")
        .and_then(toml::Value::as_table)
        .ok_or_else(|| "沒有 [session] 這一段".to_string())?;
    let time_of = |key: &str| -> Result<u32, String> {
        let text = session
            .get(key)
            .and_then(toml::Value::as_str)
            .ok_or_else(|| format!("[session] 少了 {key}"))?;
        parse_hms(text).map_err(|e| format!("[session] 的 {key}：{e}"))
    };
    let (start_s, end_s) = (time_of("start")?, time_of("end")?);
    if end_s <= start_s {
        return Err("[session] 的 end 要晚於 start".to_string());
    }
    Ok(Session { start_s, end_s })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_ac16_launch_reads_the_live_settings_file_when_it_is_there() {
        let dir = Path::new("C:/agent");
        let plain = read_launch(
            "config = \"configs/tmf_sim.toml\"
dir = \"D:/data\"
",
            dir,
        )
        .unwrap();
        assert_eq!(plain.live_config, None);
        let live = read_launch(
            "config = \"configs/tmf_sim.toml\"
dir = \"D:/data\"
live_config = \"configs/tmf_live.toml\"
",
            dir,
        )
        .unwrap();
        assert_eq!(live.live_config, Some(dir.join("configs/tmf_live.toml")));
        assert!(read_launch(
            "config = \"c\"
dir = \"d\"
live_config = 1
",
            dir
        )
        .is_err());
    }

    #[test]
    fn test_ac1_defaults_load_and_match_the_numbers_the_agent_uses() {
        let s = Settings::load(None).expect("內建的預設值要讀得進來");
        assert_eq!(s.agent_exe, "twquant-agent.exe");
        assert_eq!((s.db_host.as_str(), s.db_port), ("127.0.0.1", 5433));
        // 跟 agent 顧自己那五支程序的數字一樣（configs/tmf_sim.toml [agent]）
        assert_eq!(
            (s.restart_wait_s, s.restart_wait_max_s, s.steady_s),
            (2, 60, 120)
        );
        assert!(s.autostart_default);
    }

    #[test]
    fn test_ac1_user_file_overrides_only_what_it_names() {
        let s = Settings::load(Some("db_port = 6000\nstop_grace_s = 20\n")).unwrap();
        assert_eq!((s.db_port, s.stop_grace_s), (6000, 20));
        assert_eq!(s.ticks_stale_s, Settings::load(None).unwrap().ticks_stale_s);
    }

    #[test]
    fn test_ac1_unknown_key_is_refused_by_name() {
        let err = Settings::load(Some("db_prot = 6000\n")).unwrap_err();
        assert!(err.contains("db_prot"), "{err}");
    }

    #[test]
    fn test_ac1_wrong_type_and_silly_numbers_are_refused() {
        assert!(Settings::load(Some("db_port = \"abc\"\n")).is_err());
        let err = Settings::load(Some("stop_grace_s = 0\n")).unwrap_err();
        assert!(err.contains("stop_grace_s"), "{err}");
        let err = Settings::load(Some("restart_wait_max_s = 1\n")).unwrap_err();
        assert!(err.contains("restart_wait_max_s"), "{err}");
        assert!(Settings::load(Some("not toml at all [")).is_err());
        let err = Settings::load(Some("product_default = \"大台\"\n")).unwrap_err();
        assert!(err.contains("product_default"), "{err}");
        let err = Settings::load(Some("mini_point_value = 0.0\n")).unwrap_err();
        assert!(err.contains("mini_point_value"), "{err}");
        let err = Settings::load(Some("mini_launch_file = \"launch.toml\"\n")).unwrap_err();
        assert!(err.contains("mini_launch_file"), "{err}");
    }

    #[test]
    fn test_ac1_agent_folder_defaults_under_local_appdata() {
        let s = Settings::load(None).unwrap();
        let base = Path::new("base");
        assert_eq!(
            s.agent_dir(Some(base)).unwrap(),
            base.join("Programs/twquant-agent")
        );
        assert!(s.agent_dir(None).unwrap_err().contains("LOCALAPPDATA"));
        let s = Settings::load(Some("agent_dir = \"somewhere/else\"\n")).unwrap();
        assert_eq!(s.agent_dir(None).unwrap(), PathBuf::from("somewhere/else"));
    }

    #[test]
    fn test_ac1_launch_file_gives_data_folder_and_config_relative_to_itself() {
        let dir = std::env::temp_dir().join("install");
        let data = std::env::temp_dir().join("agent-data");
        let text = format!(
            "config = \"configs/tmf_sim.toml\"\ndir = {:?}\nstrategy = \"momentum\"\nnotify = \"send\"\n",
            data.to_string_lossy()
        );
        let launch = read_launch(&text, &dir).unwrap();
        assert_eq!(launch.data_dir, data);
        assert_eq!(launch.config, dir.join("configs/tmf_sim.toml"));
    }

    #[test]
    fn test_ac1_launch_file_problems_say_what_is_missing() {
        let dir = Path::new("x");
        assert!(read_launch("config = \"a.toml\"\n", dir)
            .unwrap_err()
            .contains("dir"));
        assert!(read_launch("dir = \"d\"\n", dir)
            .unwrap_err()
            .contains("config"));
        assert!(read_launch("dir = 5\nconfig = \"a\"\n", dir)
            .unwrap_err()
            .contains("dir"));
        assert!(read_launch("dir = [", dir)
            .unwrap_err()
            .contains("格式不對"));
    }

    #[test]
    fn test_ac1_session_times_come_from_the_trading_config() {
        let text = "mode = \"sim\"\n[session]\nstart = \"08:45:00\"\nend = \"13:45:00\"\n";
        assert_eq!(
            read_session(text),
            Ok(Session {
                start_s: 31_500,
                end_s: 49_500
            })
        );
        assert!(read_session("mode = \"sim\"\n")
            .unwrap_err()
            .contains("[session]"));
        assert!(read_session("[session]\nstart = \"08:45:00\"\n")
            .unwrap_err()
            .contains("end"));
        assert!(read_session("[session]\nstart = \"13:45\"\nend = \"08:45\"\n").is_err());
    }
}
