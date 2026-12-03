//! 今天的狀態（AC3）：讀交易程式寫給網站的那一份 `status.json`（`autotrade/export.py` 的 `snapshot`），
//! 整理成畫面要的樣子。狀態燈的優先順序跟網站一樣（`autotrade/web/src/autotrade.ts` 的 `lamp`）。

use serde::{Deserialize, Serialize};

/// 這支程式認得的狀態檔版本（`export.SCHEMA`）。
const SCHEMA: i64 = 1;

/// 燈的顏色：藍（運作）、灰（待命）、黃（要注意）、紅（要處理）、暗（收盤／沒有東西）。
#[derive(Serialize, Clone, Copy, Debug, PartialEq, Eq)]
#[serde(rename_all = "lowercase")]
pub enum Tone {
    Ok,
    Standby,
    Warn,
    Bad,
    Off,
}

/// 一顆燈：顏色、短短的名字、補充說明。
#[derive(Serialize, Clone, Debug, PartialEq, Eq)]
pub struct Lamp {
    pub tone: Tone,
    pub label: String,
    pub detail: String,
}

impl Lamp {
    pub fn new(tone: Tone, label: &str, detail: &str) -> Lamp {
        Lamp {
            tone,
            label: label.to_string(),
            detail: detail.to_string(),
        }
    }
}

#[derive(Deserialize)]
struct Raw {
    schema: i64,
    day: String,
    mode: String,
    status: String,
    state: String,
    halt: Option<String>,
    #[serde(default)]
    paused: bool,
    #[serde(default)]
    armed: Option<bool>,
    symbol: String,
    strategy: String,
    position: i64,
    avg_price: f64,
    last_price: f64,
    last_ts: String,
    open_pnl_twd: f64,
    realized_twd: f64,
    day_pnl_twd: f64,
    costs_twd: f64,
    entries: i64,
    limits: RawLimits,
    #[serde(default)]
    control: Option<RawControl>,
    fills: Vec<RawFill>,
    events: Vec<RawEvent>,
}

#[derive(Deserialize)]
struct RawLimits {
    max_entries_per_day: Option<i64>,
}

#[derive(Deserialize)]
struct RawControl {
    listening: bool,
    ok: Option<bool>,
}

#[derive(Deserialize)]
struct RawFill {
    ts: String,
    side: String,
    qty: i64,
    price: f64,
    pnl_twd: f64,
}

#[derive(Deserialize)]
struct RawEvent {
    ts: String,
    kind: String,
    text: String,
}

/// 一筆成交。
#[derive(Serialize, Clone, Debug, PartialEq)]
pub struct FillView {
    pub time: String,
    pub side: String,
    pub qty: i64,
    pub price: f64,
    pub pnl_twd: f64,
}

/// 今日大事的一則。
#[derive(Serialize, Clone, Debug, PartialEq, Eq)]
pub struct EventView {
    pub time: String,
    pub label: String,
    pub text: String,
    pub serious: bool,
}

/// 畫面上「今天」那一塊要的全部東西。金額是元。
#[derive(Serialize, Clone, Debug, PartialEq)]
pub struct DayView {
    pub lamp: Lamp,
    pub day: String,
    pub mode: String,
    pub symbol: String,
    pub strategy: String,
    pub closed: bool,
    pub position: i64,
    pub position_text: String,
    pub last_price: f64,
    pub last_time: String,
    pub day_pnl_twd: f64,
    pub realized_twd: f64,
    pub open_pnl_twd: f64,
    pub costs_twd: f64,
    pub entries: i64,
    pub max_entries: Option<i64>,
    /// 遠端指令這條路通不通；None＝交易程式沒有在聽
    pub remote_ok: Option<bool>,
    pub fills: Vec<FillView>,
    pub events: Vec<EventView>,
}

/// 停手原因（`autotrade/risk.py` 的代碼）換成白話；不認得的代碼照原樣給，不吞掉。
fn halt_text(code: &str) -> String {
    let plain = match code {
        "daily_loss" => "當日虧損到上限，今天不再進場",
        "kill" => "緊急停止，要人工解除",
        "mismatch" => "部位跟券商對不上，要人工解除",
        "order_rate" => "送單太頻繁，要人工解除",
        "broker_reject" => "連續被券商拒絕，要人工解除",
        other => other,
    };
    plain.to_string()
}

/// 今日大事文字裡括號內的停手代碼換成短名（交易程式的日誌是給程式看的，所以帶代碼）。
fn event_text(text: &str) -> String {
    let short = [
        ("（daily_loss）", "（當日虧損到上限）"),
        ("（kill）", "（緊急停止）"),
        ("（mismatch）", "（跟券商對不上）"),
        ("（order_rate）", "（送單太頻繁）"),
        ("（broker_reject）", "（連續被券商拒絕）"),
    ];
    short.iter().fold(text.to_string(), |acc, (code, plain)| {
        acc.replace(code, plain)
    })
}

/// 今日大事的分類名稱與是不是要人處理的那種。不認得的種類照原樣給。
fn event_label(kind: &str) -> (String, bool) {
    let (label, serious) = match kind {
        "halt" => ("停手", true),
        "release" => ("解除", false),
        "stop" => ("停損", true),
        "correction" => ("部位修正", true),
        "link" => ("連線", false),
        "broker_reject" => ("券商拒絕", true),
        "foreign_order" => ("不明委託", true),
        "reject" => ("風控擋下", false),
        "control" => ("遠端操作", true),
        "control_link" => ("遠端連線", false),
        other => (other, false),
    };
    (label.to_string(), serious)
}

/// `2026-12-03T09:44:58.007000+08:00` → `09:44:58`。格式不是這樣就整段照給（不猜）。
fn time_of(iso: &str) -> String {
    match iso.get(11..19) {
        Some(time) if iso.as_bytes().get(10) == Some(&b'T') => time.to_string(),
        _ => iso.to_string(),
    }
}

/// 價格去掉多餘的小數：41798.0 → 41798。
pub fn price_text(price: f64) -> String {
    if price.fract() == 0.0 {
        format!("{price:.0}")
    } else {
        format!("{price}")
    }
}

fn lamp_of(raw: &Raw) -> Lamp {
    let why = raw.halt.as_deref().map(halt_text).unwrap_or_default();
    match raw.state.as_str() {
        "halted" => return Lamp::new(Tone::Bad, "停手", &why),
        "suspended" => return Lamp::new(Tone::Bad, "暫停送單", &why),
        "link_down" => {
            return Lamp::new(Tone::Warn, "券商連線中斷", "斷線期間不送單也不刪單");
        }
        _ => {}
    }
    if raw.status == "closed" {
        return Lamp::new(Tone::Off, "已收盤", "今天不再交易");
    }
    if raw.paused {
        return Lamp::new(Tone::Warn, "暫停自動交易", "不進新單，手上的部位照常管");
    }
    match raw.armed {
        Some(false) => Lamp::new(
            Tone::Standby,
            "待命",
            "不會進新單；要交易請到網站按「開始自動交易」",
        ),
        _ => Lamp::new(Tone::Ok, "運作中", "有訊號就會進場"),
    }
}

/// 讀狀態檔的內容。讀不懂就回錯誤（不拿預設值頂替）。
pub fn day_view(text: &str) -> Result<DayView, String> {
    let raw: Raw = serde_json::from_str(text).map_err(|e| format!("狀態檔讀不懂：{e}"))?;
    if raw.schema != SCHEMA {
        return Err(format!(
            "狀態檔的版本是 {}，這支程式只認得 {SCHEMA}",
            raw.schema
        ));
    }
    let mode = match raw.mode.as_str() {
        "sim" => "模擬".to_string(),
        "live" => "真單".to_string(),
        other => other.to_string(),
    };
    let strategy = match raw.strategy.as_str() {
        "momentum" => "動能順勢".to_string(),
        "none" => "不下單（只檢查接線）".to_string(),
        other => other.to_string(),
    };
    let position_text = match raw.position {
        0 => "沒有部位".to_string(),
        n if n > 0 => format!("多 {n} 口，均價 {}", price_text(raw.avg_price)),
        n => format!("空 {} 口，均價 {}", -n, price_text(raw.avg_price)),
    };
    let fills = raw
        .fills
        .iter()
        .map(|f| FillView {
            time: time_of(&f.ts),
            side: match f.side.as_str() {
                "BUY" => "買".to_string(),
                "SELL" => "賣".to_string(),
                other => other.to_string(),
            },
            qty: f.qty,
            price: f.price,
            pnl_twd: f.pnl_twd,
        })
        .collect();
    let events = raw
        .events
        .iter()
        .map(|e| {
            let (label, serious) = event_label(&e.kind);
            EventView {
                time: time_of(&e.ts),
                label,
                text: event_text(&e.text),
                serious,
            }
        })
        .collect();
    Ok(DayView {
        lamp: lamp_of(&raw),
        closed: raw.status == "closed",
        remote_ok: match &raw.control {
            Some(control) if control.listening => control.ok,
            _ => None,
        },
        day: raw.day,
        mode,
        symbol: raw.symbol,
        strategy,
        position: raw.position,
        position_text,
        last_price: raw.last_price,
        last_time: time_of(&raw.last_ts),
        day_pnl_twd: raw.day_pnl_twd,
        realized_twd: raw.realized_twd,
        open_pnl_twd: raw.open_pnl_twd,
        costs_twd: raw.costs_twd,
        entries: raw.entries,
        max_entries: raw.limits.max_entries_per_day,
        fills,
        events,
    })
}

#[cfg(test)]
pub(crate) mod tests {
    use super::*;

    /// 2026-12-03 這台電腦上真的那一份狀態檔（模擬，收盤後）。
    pub(crate) const REAL: &str = r#"{"armed":true,"avg_price":0.0,"contract":{"commission_twd":15.0,"point_value":10.0,"tax_rate":2e-05},"control":{"checked_at":"2026-12-03T13:45:58.488445+08:00","last_command_id":84,"listening":true,"ok":true,"poll_s":2.0},"corrected":false,"costs_twd":92.0,"day":"2026-12-03","day_pnl_twd":-22.0,"entries":2,"events":[{"kind":"reject","text":"待命中（還沒按啟動），不送進場單 BUY 1 口（待命期間之後的不再一一記錄）","ts":"2026-12-03T09:07:09.687000+08:00"},{"kind":"control","text":"收到遠端啟動（第 84 號，09:38:39 按下）","ts":"2026-12-03T09:38:40.659044+08:00"}],"fills":[{"pnl_twd":-23.0,"price":41798.0,"qty":1,"side":"BUY","ts":"2026-12-03T09:44:58.007000+08:00"},{"pnl_twd":-353.0,"price":41765.0,"qty":1,"side":"SELL","ts":"2026-12-03T09:49:02.871000+08:00"},{"pnl_twd":-23.0,"price":41924.0,"qty":1,"side":"BUY","ts":"2026-12-03T10:01:58.577000+08:00"},{"pnl_twd":377.0,"price":41964.0,"qty":1,"side":"SELL","ts":"2026-12-03T10:05:00.745000+08:00"}],"halt":null,"last_price":42002.0,"last_ts":"2026-12-03T13:44:59.991000+08:00","limits":{"daily_loss_limit_twd":null,"max_entries_per_day":6,"max_position":1,"position_stop_loss_twd":null},"mode":"sim","open_pnl_twd":0.0,"paused":false,"position":0,"realized_twd":-22.0,"schema":1,"sim":{"latency_s":0.5,"slippage_points":1.0},"source":"live","state":"ok","status":"closed","strategy":"momentum","symbol":"TMF","updated_at":"2026-12-03T13:44:59.991000+08:00"}"#;

    /// 把真的那一份改幾個欄位（測各種狀態用）。
    pub(crate) fn with(changes: &[(&str, serde_json::Value)]) -> String {
        let mut value: serde_json::Value = serde_json::from_str(REAL).unwrap();
        for (key, new) in changes {
            value[*key] = new.clone();
        }
        value.to_string()
    }

    fn live(changes: &[(&str, serde_json::Value)]) -> DayView {
        let mut all = vec![("status", serde_json::json!("live"))];
        all.extend_from_slice(changes);
        day_view(&with(&all)).unwrap()
    }

    #[test]
    fn test_ac3_real_status_file_reads_into_plain_words() {
        let view = day_view(REAL).unwrap();
        assert_eq!(view.lamp, Lamp::new(Tone::Off, "已收盤", "今天不再交易"));
        assert_eq!(
            (view.mode.as_str(), view.strategy.as_str()),
            ("模擬", "動能順勢")
        );
        assert_eq!(view.position_text, "沒有部位");
        assert_eq!((view.day_pnl_twd, view.costs_twd), (-22.0, 92.0));
        assert_eq!((view.entries, view.max_entries), (2, Some(6)));
        assert_eq!(view.last_time, "13:44:59");
        assert_eq!(view.remote_ok, Some(true));
        assert_eq!(view.fills.len(), 4);
        assert_eq!(
            view.fills[1],
            FillView {
                time: "09:49:02".into(),
                side: "賣".into(),
                qty: 1,
                price: 41765.0,
                pnl_twd: -353.0
            }
        );
        assert_eq!(view.events[1].label, "遠端操作");
        assert!(view.events[1].serious && !view.events[0].serious);
    }

    #[test]
    fn test_ac3_lamp_priority_matches_the_website() {
        use serde_json::json;
        // 停手最優先，連已收盤、待命都蓋過
        let v = day_view(&with(&[
            ("state", json!("halted")),
            ("halt", json!("kill")),
        ]))
        .unwrap();
        assert_eq!(v.lamp, Lamp::new(Tone::Bad, "停手", "緊急停止，要人工解除"));
        let v = live(&[("state", json!("suspended")), ("halt", json!("order_rate"))]);
        assert_eq!(
            (v.lamp.tone, v.lamp.label.as_str()),
            (Tone::Bad, "暫停送單")
        );
        let v = live(&[("state", json!("link_down")), ("armed", json!(false))]);
        assert_eq!(
            (v.lamp.tone, v.lamp.label.as_str()),
            (Tone::Warn, "券商連線中斷")
        );
        // 盤中：暫停 → 待命 → 運作中
        let v = live(&[("paused", json!(true)), ("armed", json!(false))]);
        assert_eq!(
            (v.lamp.tone, v.lamp.label.as_str()),
            (Tone::Warn, "暫停自動交易")
        );
        let v = live(&[("armed", json!(false))]);
        assert_eq!(
            (v.lamp.tone, v.lamp.label.as_str()),
            (Tone::Standby, "待命")
        );
        let v = live(&[("armed", json!(true))]);
        assert_eq!((v.lamp.tone, v.lamp.label.as_str()), (Tone::Ok, "運作中"));
    }

    #[test]
    fn test_ac3_unknown_halt_code_is_shown_as_is_not_swallowed() {
        use serde_json::json;
        let v = live(&[("state", json!("halted")), ("halt", json!("new_reason"))]);
        assert_eq!(v.lamp.detail, "new_reason");
    }

    #[test]
    fn test_ac3_position_reads_as_long_or_short_with_average_price() {
        use serde_json::json;
        let v = live(&[("position", json!(1)), ("avg_price", json!(41798.0))]);
        assert_eq!(v.position_text, "多 1 口，均價 41798");
        let v = live(&[("position", json!(-2)), ("avg_price", json!(41800.5))]);
        assert_eq!(v.position_text, "空 2 口，均價 41800.5");
    }

    #[test]
    fn test_ac3_old_status_without_armed_or_control_still_reads() {
        let mut value: serde_json::Value = serde_json::from_str(REAL).unwrap();
        let map = value.as_object_mut().unwrap();
        map.remove("armed");
        map.remove("paused");
        map.remove("control");
        map.insert("status".into(), serde_json::json!("live"));
        let v = day_view(&value.to_string()).unwrap();
        assert_eq!(v.lamp.label, "運作中");
        assert_eq!(v.remote_ok, None);
    }

    #[test]
    fn test_ac3_unreadable_or_wrong_version_is_an_error_not_a_default() {
        use serde_json::json;
        assert!(day_view("").unwrap_err().contains("讀不懂"));
        assert!(day_view("{\"schema\":1}").unwrap_err().contains("讀不懂"));
        assert!(day_view(&with(&[("schema", json!(2))]))
            .unwrap_err()
            .contains("版本"));
    }

    #[test]
    fn test_ac3_event_text_swaps_halt_codes_for_plain_words() {
        assert_eq!(event_text("停手（kill）：遠端"), "停手（緊急停止）：遠端");
        assert_eq!(event_text("停手（whatever）"), "停手（whatever）");
        assert_eq!(time_of("not a time"), "not a time");
    }
}
