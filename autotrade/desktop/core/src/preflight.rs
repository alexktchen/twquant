//! 開機前檢查（AC8）：缺什麼就白話講出來。這裡只把事實變成文字；事實是 [`crate::shell`] 去看的。

use serde::Serialize;

use crate::clock::{age_text, hm, span_text, TaipeiTime};
use crate::settings::Session;

/// 一項檢查的結果：沒問題、只是說明、要注意、有問題。
#[derive(Serialize, Clone, Copy, Debug, PartialEq, Eq)]
#[serde(rename_all = "lowercase")]
pub enum Level {
    Ok,
    Info,
    Warn,
    Bad,
}

/// 一項檢查。
#[derive(Serialize, Clone, Debug, PartialEq, Eq)]
pub struct Check {
    pub id: String,
    pub level: Level,
    pub title: String,
    pub detail: String,
}

fn check(id: &str, level: Level, title: &str, detail: String) -> Check {
    Check {
        id: id.to_string(),
        level,
        title: title.to_string(),
        detail,
    }
}

/// 現在是盤的哪一段。
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Market {
    /// 讀不到開收盤時間
    Unknown,
    Weekend,
    BeforeOpen {
        opens_in_s: u32,
    },
    Open {
        since_open_s: u32,
    },
    Closed,
}

/// 照台北時間與交易設定檔的開收盤時間判斷。國定假日不知道（會當成一般的日子）。
pub fn market(now: &TaipeiTime, session: Option<&Session>) -> Market {
    let Some(session) = session else {
        return Market::Unknown;
    };
    if now.is_weekend() {
        return Market::Weekend;
    }
    let second = now.second_of_day;
    if second < session.start_s {
        Market::BeforeOpen {
            opens_in_s: session.start_s - second,
        }
    } else if second <= session.end_s {
        Market::Open {
            since_open_s: second - session.start_s,
        }
    } else {
        Market::Closed
    }
}

/// 這一輪看到的事實。
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Facts {
    /// 使用者的設定檔讀不懂（這時候用的是預設值）
    pub settings_error: Option<String>,
    pub exe_path: String,
    pub exe_found: bool,
    pub launch_path: String,
    pub launch_error: Option<String>,
    /// 紀錄資料夾；讀不到 launch.toml 時不知道
    pub data_dir: Option<String>,
    pub data_dir_found: bool,
    pub session_error: Option<String>,
    /// 本機資料庫的埠通不通；還沒檢查過是 None
    pub db_open: Option<bool>,
    pub db_addr: String,
    pub market: Market,
    /// 開盤時間（`08:45`），訊息裡用
    pub open_hm: String,
    pub agent_running: bool,
    /// 今天的行情檔多久沒變大；今天還沒有行情檔是 None
    pub ticks_age_s: Option<i64>,
    pub autostart: Option<bool>,
}

const HOLIDAY_NOTE: &str = "今天休市的話不用理會。";

fn recorder(facts: &Facts, ticks_stale_s: i64) -> Check {
    let title = "行情有沒有在進來";
    let id = "recorder";
    match facts.market {
        Market::Unknown => check(
            id,
            Level::Info,
            title,
            "不知道開收盤時間，沒辦法判斷現在該不該有行情。".to_string(),
        ),
        Market::Weekend => check(id, Level::Info, title, "今天是週末，沒有行情是正常的。".to_string()),
        Market::BeforeOpen { opens_in_s } => check(
            id,
            Level::Info,
            title,
            format!(
                "還沒開盤（{} 開盤，還有{}）。開盤前沒辦法知道行情錄製程式開了沒：請確認它已經開著。",
                facts.open_hm,
                span_text(i64::from(opens_in_s))
            ),
        ),
        Market::Open { since_open_s } => {
            if !facts.agent_running {
                return check(
                    id,
                    Level::Bad,
                    title,
                    "現在是盤中，但交易程式沒有在跑，行情沒有人在接。".to_string(),
                );
            }
            match facts.ticks_age_s {
                Some(age) if age <= ticks_stale_s => {
                    check(id, Level::Ok, title, format!("有在進來（最後一筆 {}）。", age_text(age)))
                }
                Some(age) => check(
                    id,
                    Level::Bad,
                    title,
                    format!(
                        "行情停住了：最後一筆是 {}。行情錄製程式還開著嗎？本機資料庫還在嗎？",
                        age_text(age)
                    ),
                ),
                None if i64::from(since_open_s) <= ticks_stale_s => {
                    check(id, Level::Info, title, "剛開盤，在等第一筆行情。".to_string())
                }
                None => check(
                    id,
                    Level::Bad,
                    title,
                    format!(
                        "開盤{}了，今天一筆行情都還沒進來。行情錄製程式有開嗎？本機資料庫有開嗎？{HOLIDAY_NOTE}",
                        span_text(i64::from(since_open_s))
                    ),
                ),
            }
        }
        Market::Closed => match facts.ticks_age_s {
            Some(_) => check(
                id,
                Level::Info,
                title,
                "今天已經收盤。有沒有漏錄請看下面「漏錄檢查」那一區。".to_string(),
            ),
            None => check(
                id,
                Level::Warn,
                title,
                format!("今天已經收盤，但整天沒有行情檔：不是休市，就是整天沒錄到。{HOLIDAY_NOTE}"),
            ),
        },
    }
}

/// 全部的檢查，照畫面上的順序。
pub fn checks(facts: &Facts, ticks_stale_s: i64) -> Vec<Check> {
    let mut out = Vec::new();
    if let Some(error) = &facts.settings_error {
        out.push(check(
            "settings",
            Level::Bad,
            "這個程式的設定檔",
            format!("讀不懂，現在用的是預設值：{error}"),
        ));
    }
    out.push(if facts.exe_found {
        check(
            "agent",
            Level::Ok,
            "交易程式",
            format!("已安裝（{}）。", facts.exe_path),
        )
    } else {
        check(
            "agent",
            Level::Bad,
            "交易程式",
            format!(
                "找不到 {}。請先執行交易程式的安裝檔（twquant-agent-setup.exe）。",
                facts.exe_path
            ),
        )
    });
    out.push(match &facts.launch_error {
        None => check(
            "launch",
            Level::Ok,
            "啟動設定檔",
            format!("讀得到（{}）。", facts.launch_path),
        ),
        Some(error) => check(
            "launch",
            Level::Bad,
            "啟動設定檔",
            format!("{} 有問題：{error}", facts.launch_path),
        ),
    });
    if let Some(dir) = &facts.data_dir {
        out.push(if facts.data_dir_found {
            check("data", Level::Ok, "紀錄資料夾", dir.clone())
        } else {
            check(
                "data",
                Level::Info,
                "紀錄資料夾",
                format!("{dir} 還不存在；交易程式第一次開起來會自己建。"),
            )
        });
    }
    if let Some(error) = &facts.session_error {
        out.push(check(
            "session",
            Level::Warn,
            "開收盤時間",
            format!("讀不到，所以沒辦法判斷盤中該不該有行情：{error}"),
        ));
    }
    out.push(match facts.db_open {
        Some(true) => check("db", Level::Ok, "本機資料庫", format!("連得到（{}）。", facts.db_addr)),
        Some(false) => check(
            "db",
            Level::Bad,
            "本機資料庫",
            format!(
                "連不到 {}。Docker Desktop 有開嗎？沒開的話行情進不了資料庫，會整段漏錄。這個程式不會自己去開 Docker。",
                facts.db_addr
            ),
        ),
        None => check("db", Level::Info, "本機資料庫", "正在檢查…".to_string()),
    });
    out.push(recorder(facts, ticks_stale_s));
    out.push(match facts.autostart {
        Some(true) => check(
            "autostart",
            Level::Ok,
            "開機自動啟動",
            "已打開：登入 Windows 之後會自己起來。".to_string(),
        ),
        Some(false) => check(
            "autostart",
            Level::Warn,
            "開機自動啟動",
            "沒有打開：電腦重開機之後不會自己起來，行情會漏錄。".to_string(),
        ),
        None => check(
            "autostart",
            Level::Info,
            "開機自動啟動",
            "不知道有沒有打開（讀不到 Windows 的設定）。".to_string(),
        ),
    });
    out
}

/// 開盤時間的文字（沒有 session 就是空的）。
pub fn open_hm(session: Option<&Session>) -> String {
    session.map(|s| hm(s.start_s)).unwrap_or_default()
}

#[cfg(test)]
pub(crate) mod tests {
    use super::*;
    use crate::clock::taipei;

    const SESSION: Session = Session {
        start_s: 31_500,
        end_s: 49_500,
    };
    /// 2026-12-03（星期四）00:00:00 台北
    const THURSDAY: i64 = 1_796_227_200;

    pub(crate) fn good() -> Facts {
        Facts {
            settings_error: None,
            exe_path: "C:/agent/twquant-agent.exe".into(),
            exe_found: true,
            launch_path: "C:/agent/launch.toml".into(),
            launch_error: None,
            data_dir: Some("D:/data".into()),
            data_dir_found: true,
            session_error: None,
            db_open: Some(true),
            db_addr: "127.0.0.1:5433".into(),
            market: Market::Open { since_open_s: 600 },
            open_hm: "08:45".into(),
            agent_running: true,
            ticks_age_s: Some(2),
            autostart: Some(true),
        }
    }

    fn level_of(checks: &[Check], id: &str) -> Level {
        checks
            .iter()
            .find(|c| c.id == id)
            .unwrap_or_else(|| panic!("沒有 {id}"))
            .level
    }

    fn detail_of(checks: &[Check], id: &str) -> String {
        checks.iter().find(|c| c.id == id).unwrap().detail.clone()
    }

    #[test]
    fn test_ac8_market_phase_follows_taipei_clock_and_session() {
        let at = |second: i64| taipei(THURSDAY + second);
        assert_eq!(market(&at(0), None), Market::Unknown);
        assert_eq!(
            market(&at(31_500 - 60), Some(&SESSION)),
            Market::BeforeOpen { opens_in_s: 60 }
        );
        assert_eq!(
            market(&at(31_500), Some(&SESSION)),
            Market::Open { since_open_s: 0 }
        );
        assert_eq!(
            market(&at(49_500), Some(&SESSION)),
            Market::Open {
                since_open_s: 18_000
            }
        );
        assert_eq!(market(&at(49_501), Some(&SESSION)), Market::Closed);
        // 兩天後是星期六
        assert_eq!(
            market(&taipei(THURSDAY + 2 * 86_400 + 36_000), Some(&SESSION)),
            Market::Weekend
        );
    }

    #[test]
    fn test_ac8_everything_fine_has_no_warnings() {
        let all = checks(&good(), 90);
        assert!(all.iter().all(|c| c.level == Level::Ok), "{all:?}");
        let ids: Vec<&str> = all.iter().map(|c| c.id.as_str()).collect();
        assert_eq!(
            ids,
            vec!["agent", "launch", "data", "db", "recorder", "autostart"]
        );
    }

    #[test]
    fn test_ac8_database_port_closed_says_docker_and_that_we_will_not_start_it() {
        let facts = Facts {
            db_open: Some(false),
            ..good()
        };
        let all = checks(&facts, 90);
        assert_eq!(level_of(&all, "db"), Level::Bad);
        let detail = detail_of(&all, "db");
        assert!(
            detail.contains("Docker") && detail.contains("不會自己去開"),
            "{detail}"
        );
        assert!(detail.contains("127.0.0.1:5433"), "{detail}");
    }

    #[test]
    fn test_ac8_ticks_stalled_during_the_session_is_bad() {
        let stalled = Facts {
            ticks_age_s: Some(91),
            ..good()
        };
        assert_eq!(level_of(&checks(&stalled, 90), "recorder"), Level::Bad);
        let edge = Facts {
            ticks_age_s: Some(90),
            ..good()
        };
        assert_eq!(level_of(&checks(&edge, 90), "recorder"), Level::Ok);
    }

    #[test]
    fn test_ac8_no_ticks_yet_gets_a_grace_period_right_after_the_open() {
        let just_open = Facts {
            market: Market::Open { since_open_s: 90 },
            ticks_age_s: None,
            ..good()
        };
        assert_eq!(level_of(&checks(&just_open, 90), "recorder"), Level::Info);
        let late = Facts {
            market: Market::Open { since_open_s: 91 },
            ticks_age_s: None,
            ..good()
        };
        let all = checks(&late, 90);
        assert_eq!(level_of(&all, "recorder"), Level::Bad);
        assert!(detail_of(&all, "recorder").contains("休市"));
    }

    #[test]
    fn test_ac8_session_open_but_agent_not_running_is_bad() {
        let facts = Facts {
            agent_running: false,
            ..good()
        };
        let all = checks(&facts, 90);
        assert_eq!(level_of(&all, "recorder"), Level::Bad);
        assert!(detail_of(&all, "recorder").contains("交易程式沒有在跑"));
    }

    #[test]
    fn test_ac8_outside_the_session_each_period_says_its_own_thing() {
        let before = Facts {
            market: Market::BeforeOpen { opens_in_s: 1800 },
            ticks_age_s: None,
            ..good()
        };
        let all = checks(&before, 90);
        assert_eq!(level_of(&all, "recorder"), Level::Info);
        let detail = detail_of(&all, "recorder");
        assert!(
            detail.contains("08:45") && detail.contains("30 分鐘"),
            "{detail}"
        );

        let weekend = Facts {
            market: Market::Weekend,
            ticks_age_s: None,
            ..good()
        };
        assert_eq!(level_of(&checks(&weekend, 90), "recorder"), Level::Info);

        let closed_empty = Facts {
            market: Market::Closed,
            ticks_age_s: None,
            ..good()
        };
        assert_eq!(
            level_of(&checks(&closed_empty, 90), "recorder"),
            Level::Warn
        );
        let closed = Facts {
            market: Market::Closed,
            ticks_age_s: Some(30_000),
            ..good()
        };
        assert_eq!(level_of(&checks(&closed, 90), "recorder"), Level::Info);
    }

    #[test]
    fn test_ac8_missing_install_and_broken_files_name_the_file() {
        let facts = Facts {
            exe_found: false,
            launch_error: Some("少了 dir（要是一段文字）".into()),
            data_dir: None,
            session_error: Some("沒有 [session] 這一段".into()),
            settings_error: Some("設定檔有不認得的項目：db_prot".into()),
            market: Market::Unknown,
            ..good()
        };
        let all = checks(&facts, 90);
        assert_eq!(level_of(&all, "settings"), Level::Bad);
        assert_eq!(level_of(&all, "agent"), Level::Bad);
        assert!(detail_of(&all, "agent").contains("twquant-agent-setup.exe"));
        assert_eq!(level_of(&all, "launch"), Level::Bad);
        assert!(detail_of(&all, "launch").contains("C:/agent/launch.toml"));
        assert_eq!(level_of(&all, "session"), Level::Warn);
        assert!(all.iter().all(|c| c.id != "data"));
        assert_eq!(level_of(&all, "recorder"), Level::Info);
    }

    #[test]
    fn test_ac8_autostart_off_is_a_warning() {
        let off = Facts {
            autostart: Some(false),
            ..good()
        };
        assert_eq!(level_of(&checks(&off, 90), "autostart"), Level::Warn);
        let unknown = Facts {
            autostart: None,
            ..good()
        };
        assert_eq!(level_of(&checks(&unknown, 90), "autostart"), Level::Info);
    }
}
