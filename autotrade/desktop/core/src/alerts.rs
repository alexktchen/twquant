//! Windows 通知（AC10）：哪些事要跳通知、同一則多久內不重複。只發警告類；成交不發（手機通知已經有）。

use std::collections::HashMap;

use crate::logtail::{Kind, Line};
use crate::preflight::{Check, Level};
use crate::supervise::Event;

/// 一則通知。`key` 相同的算同一則。
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Toast {
    pub key: String,
    pub title: String,
    pub body: String,
}

fn toast(key: String, title: &str, body: String) -> Toast {
    Toast {
        key,
        title: title.to_string(),
        body,
    }
}

/// 結束碼的白話。Windows 的結束碼常常是一長串數字，照給，前面加說明。
fn code_text(code: Option<i64>) -> String {
    match code {
        Some(code) => format!("結束碼 {code}"),
        None => "不知道結束碼".to_string(),
    }
}

/// 顧程序的那一半發生的事 → 畫面紀錄上的一句話。
pub fn event_text(event: &Event) -> String {
    match event {
        Event::Started { pid } => format!("把交易程式開起來了（程序編號 {pid}）"),
        Event::Adopted { pid: Some(pid) } => {
            format!("已經有一個交易程式在跑（程序編號 {pid}）：接手顯示，不再開第二個")
        }
        Event::Adopted { pid: None } => {
            "今天的資料夾有人在更新（有一個交易程式在跑，但不是安裝的那一份）：不再開第二個"
                .to_string()
        }
        Event::Died {
            code,
            lived_s,
            retry_in_s,
            ..
        } => format!(
            "交易程式自己結束了（{}，活了 {lived_s} 秒）：{retry_in_s} 秒後重開",
            code_text(*code)
        ),
        Event::SpawnFailed { error, retry_in_s } => {
            format!("交易程式開不起來：{error}（{retry_in_s} 秒後再試）")
        }
        Event::Blocked { reason } => format!("現在沒辦法開交易程式：{reason}"),
        Event::StopAsked { pid } => format!("請交易程式結束（程序編號 {pid}）：等它自己收尾"),
        Event::StopForced { pid } => format!("交易程式沒有自己結束：強制結束（程序編號 {pid}）"),
        Event::StopProblem { error } => format!("關交易程式的時候出了問題：{error}"),
        Event::Stopped { forced: false } => "交易程式已經關掉".to_string(),
        Event::Stopped { forced: true } => "交易程式已經被強制關掉".to_string(),
        Event::CannotStop => {
            "這個交易程式不是這裡開的，也找不到是哪一支程序：請到它自己的視窗按 Ctrl+C".to_string()
        }
    }
}

/// 顧程序的那一半發生的事裡，要跳通知的那幾種。
pub fn for_event(event: &Event) -> Option<Toast> {
    let body = event_text(event);
    match event {
        Event::Died { .. } => Some(toast("agent-died".into(), "交易程式自己結束了", body)),
        Event::SpawnFailed { .. } => Some(toast("agent-spawn".into(), "交易程式開不起來", body)),
        Event::Blocked { reason } => Some(toast(
            format!("agent-blocked:{reason}"),
            "交易程式沒有在跑",
            body,
        )),
        Event::StopForced { .. } | Event::StopProblem { .. } | Event::CannotStop => {
            Some(toast("agent-stop".into(), "關交易程式不順利", body))
        }
        Event::Started { .. }
        | Event::Adopted { .. }
        | Event::StopAsked { .. }
        | Event::Stopped { .. } => None,
    }
}

/// agent 的紀錄裡，要跳通知的那幾行：警告（含有問題的漏錄檢查）與某一支程序自己結束。
pub fn for_line(line: &Line) -> Option<Toast> {
    let title = match line.kind {
        Kind::Warn if line.record_check => "行情可能漏錄",
        Kind::Warn => "交易程式的警告",
        Kind::Trouble => "交易程式裡有一支程序自己結束了",
        Kind::Normal | Kind::Check | Kind::Remote => return None,
    };
    Some(toast(
        format!("line:{}:{}", line.source, line.text),
        title,
        line.text.clone(),
    ))
}

/// 同一則 `repeat_s` 秒內不重複。
#[derive(Debug)]
pub struct Throttle {
    repeat_s: i64,
    last: HashMap<String, i64>,
}

impl Throttle {
    pub fn new(repeat_s: i64) -> Throttle {
        Throttle {
            repeat_s,
            last: HashMap::new(),
        }
    }

    /// 這一則現在可不可以發（可以的話就記下時間）。
    pub fn allow(&mut self, key: &str, now: i64) -> bool {
        match self.last.get(key) {
            Some(at) if now - *at < self.repeat_s => false,
            _ => {
                self.last.retain(|_, at| now - *at < self.repeat_s);
                self.last.insert(key.to_string(), now);
                true
            }
        }
    }
}

/// 盯著開機前檢查：某一項從不是紅的變成紅的（或一開始就是紅的）就要通知。
#[derive(Debug, Default)]
pub struct CheckWatch {
    bad: HashMap<String, String>,
}

impl CheckWatch {
    pub fn new() -> CheckWatch {
        CheckWatch::default()
    }

    /// 這一輪新變紅的那幾項。紅的時候內容變了（例：換了一個原因）不重複講；先變好再變紅才再講一次。
    pub fn turned_bad(&mut self, checks: &[Check]) -> Vec<Toast> {
        let mut out = Vec::new();
        for item in checks {
            let was_bad = self.bad.contains_key(&item.id);
            if item.level == Level::Bad {
                if !was_bad {
                    out.push(toast(
                        format!("check:{}", item.id),
                        &format!("{}有問題", item.title),
                        item.detail.clone(),
                    ));
                }
                self.bad.insert(item.id.clone(), item.detail.clone());
            } else if was_bad {
                self.bad.remove(&item.id);
            }
        }
        // 這一輪沒出現的項目（例：設定檔修好了，那一項整個消失）也算變好
        self.bad
            .retain(|id, _| checks.iter().any(|item| item.id == *id));
        out
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::logtail::parse;
    use crate::preflight::tests::good;
    use crate::preflight::{checks, Facts};

    #[test]
    fn test_ac10_only_warning_lines_raise_a_toast() {
        let missed = parse(
            "2026-11-30 20:22:02 [ticks] 20:22:01 ※ ⚠ 讀不到行情資料庫，沒辦法檢查今天有沒有漏錄",
        );
        let toast = for_line(&missed).expect("有問題的漏錄檢查要通知");
        assert_eq!(toast.title, "行情可能漏錄");
        assert!(toast.body.starts_with("讀不到行情資料庫"));

        let died = parse("2026-11-29 00:55:58 00:55:58 run 自己結束了（結束碼 3221226091，活了 1 秒）：4 秒後重開。原因看 run.log");
        assert_eq!(
            for_line(&died).unwrap().title,
            "交易程式裡有一支程序自己結束了"
        );

        // 沒問題的檢查、成交、遠端操作、一般的話都不通知
        for quiet in [
            "2026-12-03 13:47:01 [ticks] 13:47:00 ※ 今天的行情檢查過了：沒有發現漏錄。",
            "2026-12-03 09:44:58 [run] 09:44:58  S000001 BUY 1 口 41798.0",
            "2026-12-03 09:38:41 [run] 09:38:40  收到遠端啟動（第 84 號，09:38:39 按下）",
            "2026-12-03 08:44:45 [run] 08:44:45 還沒開盤（08:45 開盤），等行情中。",
        ] {
            assert_eq!(for_line(&parse(quiet)), None, "{quiet}");
        }
    }

    #[test]
    fn test_ac10_agent_death_and_failures_raise_a_toast_but_normal_starts_do_not() {
        let died = Event::Died {
            code: Some(3_221_226_091),
            lived_s: 1,
            retry_in_s: 4,
            ours: true,
        };
        let toast = for_event(&died).unwrap();
        assert_eq!(toast.title, "交易程式自己結束了");
        assert!(
            toast.body.contains("3221226091") && toast.body.contains("4 秒後重開"),
            "{}",
            toast.body
        );
        assert!(for_event(&Event::SpawnFailed {
            error: "拒絕存取".into(),
            retry_in_s: 2
        })
        .is_some());
        assert!(for_event(&Event::Blocked {
            reason: "找不到".into()
        })
        .is_some());
        for quiet in [
            Event::Started { pid: 1 },
            Event::Adopted { pid: Some(1) },
            Event::StopAsked { pid: 1 },
            Event::Stopped { forced: false },
        ] {
            assert_eq!(for_event(&quiet), None, "{quiet:?}");
            assert!(!event_text(&quiet).is_empty());
        }
    }

    #[test]
    fn test_ac10_the_same_toast_is_not_repeated_within_the_window() {
        let mut throttle = Throttle::new(600);
        assert!(throttle.allow("a", 1000));
        assert!(!throttle.allow("a", 1001));
        assert!(!throttle.allow("a", 1599));
        assert!(throttle.allow("b", 1001));
        assert!(throttle.allow("a", 1600));
    }

    #[test]
    fn test_ac10_a_check_turning_bad_is_told_once_until_it_recovers() {
        let mut watch = CheckWatch::new();
        let fine = checks(&good(), 90);
        let down = checks(
            &Facts {
                db_open: Some(false),
                ..good()
            },
            90,
        );
        assert!(watch.turned_bad(&fine).is_empty());
        let toasts = watch.turned_bad(&down);
        assert_eq!(toasts.len(), 1);
        assert_eq!(toasts[0].title, "本機資料庫有問題");
        assert!(toasts[0].body.contains("Docker"));
        // 還是壞的：不重複
        assert!(watch.turned_bad(&down).is_empty());
        // 好了再壞：再講一次
        assert!(watch.turned_bad(&fine).is_empty());
        assert_eq!(watch.turned_bad(&down).len(), 1);
    }

    #[test]
    fn test_ac10_bad_from_the_very_first_look_is_told() {
        // 開機後 Docker 還沒起來：第一次檢查就是紅的，也要通知
        let mut watch = CheckWatch::new();
        let down = checks(
            &Facts {
                db_open: Some(false),
                ..good()
            },
            90,
        );
        assert_eq!(watch.turned_bad(&down).len(), 1);
    }
}
