//! 元大帳戶的餘額（SPEC A-026）：讀 agent 每天資料夾裡的帳戶檔（`autotrade/account.py` 的 `snapshot`），
//! 整理成畫面要的樣子。只讀這個檔：桌面程式不連元大、不碰帳密、不能下單。

use std::fs;
use std::io;
use std::path::Path;

use serde::{Deserialize, Serialize};

use crate::names::ACCOUNT_NAME;
use crate::status::{Lamp, Tone};
use crate::view::file_age_s;

/// 這支程式認得的帳戶檔版本（`account.SCHEMA`）。
const SCHEMA: i64 = 1;

#[derive(Deserialize)]
struct Raw {
    schema: i64,
    account: String,
    ok: bool,
    error: Option<String>,
    checked_at: Option<String>,
    numbers: Option<RawNumbers>,
    open_lots: Option<i64>,
}

#[derive(Deserialize)]
struct RawNumbers {
    equity: f64,
    available: f64,
    withdrawable: f64,
    initial_margin: f64,
    maintenance_margin: f64,
    risk_rate: f64,
    open_pnl: f64,
    closed_pnl: f64,
    balance: f64,
    margin_call: f64,
}

/// 一格數字：名字、大字、一行小字；bad＝要注意（沒錢、要追繳）。
#[derive(Serialize, Clone, Debug, PartialEq, Eq)]
pub struct Tile {
    pub label: String,
    pub value: String,
    pub sub: String,
    pub bad: bool,
}

/// 畫面上「元大帳戶」那一塊。
#[derive(Serialize, Clone, Debug, PartialEq, Eq)]
pub struct AccountView {
    pub lamp: Lamp,
    /// 帳號（只有末三碼）
    pub account: String,
    /// 最後一次查到的時間 `22:29:04`；還沒查到過是空的
    pub checked: String,
    pub tiles: Vec<Tile>,
}

/// 金額：`123,456 元`、`-120 元`。
pub fn yuan(v: f64) -> String {
    let n = v.round() as i64;
    let digits = n.unsigned_abs().to_string();
    let mut out = String::new();
    for (i, c) in digits.chars().enumerate() {
        if i > 0 && (digits.len() - i).is_multiple_of(3) {
            out.push(',');
        }
        out.push(c);
    }
    format!("{}{out} 元", if n < 0 { "-" } else { "" })
}

/// `2026-12-03T22:29:04+08:00` → `22:29:04`。
fn hms(iso: &str) -> String {
    iso.get(11..19).unwrap_or(iso).to_string()
}

/// 帳戶檔的內容 → 畫面那一塊。age_s＝檔案幾秒以前寫的；超過 stale_s 就亮黃燈（agent 或元大那一支沒在查了）。
pub fn account_view(text: &str, age_s: Option<i64>, stale_s: i64) -> Result<AccountView, String> {
    let raw: Raw = serde_json::from_str(text).map_err(|e| format!("帳戶檔讀不懂：{e}"))?;
    if raw.schema != SCHEMA {
        return Err(format!(
            "帳戶檔是第 {} 版，這一版桌面程式只看得懂第 {SCHEMA} 版",
            raw.schema
        ));
    }
    let lamp = match age_s {
        Some(age) if age > stale_s => Lamp::new(
            Tone::Warn,
            "帳戶資料是舊的",
            &format!("{} 分鐘沒更新。", age / 60),
        ),
        _ if !raw.ok => Lamp::new(
            Tone::Warn,
            "這一次沒查到",
            raw.error.as_deref().unwrap_or(""),
        ),
        _ => Lamp::new(
            Tone::Ok,
            "已查到",
            "每隔幾分鐘登入元大查一次，只查詢、不下單。",
        ),
    };
    let tiles = match &raw.numbers {
        None => Vec::new(),
        Some(n) => vec![
            Tile {
                label: "權益數".to_string(),
                value: yuan(n.equity),
                sub: format!("本日餘額 {}", yuan(n.balance)),
                bad: false,
            },
            Tile {
                label: "可用保證金".to_string(),
                value: yuan(n.available),
                sub: format!("可出金 {}", yuan(n.withdrawable)),
                bad: n.available <= 0.0,
            },
            Tile {
                label: "未平倉".to_string(),
                value: raw
                    .open_lots
                    .map_or("—".to_string(), |lots| format!("{lots} 口")),
                sub: format!(
                    "浮動損益 {}・今日平倉 {}",
                    yuan(n.open_pnl),
                    yuan(n.closed_pnl)
                ),
                bad: false,
            },
            Tile {
                label: "保證金".to_string(),
                value: yuan(n.initial_margin),
                sub: if n.margin_call > 0.0 {
                    format!("要追繳 {}", yuan(n.margin_call))
                } else {
                    format!(
                        "維持 {}・風險指標 {:.0}%",
                        yuan(n.maintenance_margin),
                        n.risk_rate
                    )
                },
                bad: n.margin_call > 0.0,
            },
        ],
    };
    Ok(AccountView {
        lamp,
        account: raw.account,
        checked: raw.checked_at.as_deref().map(hms).unwrap_or_default(),
        tiles,
    })
}

/// 讀今天資料夾裡的帳戶檔。沒有這個檔＝這台的 agent 沒在查（設定檔沒有 `[account]`），回 None。
pub fn read_account(day_dir: &Path, now: i64, stale_s: i64) -> Option<AccountView> {
    let path = day_dir.join(ACCOUNT_NAME);
    let text = match fs::read_to_string(&path) {
        Ok(text) => text,
        Err(e) if e.kind() == io::ErrorKind::NotFound => return None,
        Err(e) => {
            return Some(AccountView {
                lamp: Lamp::new(Tone::Warn, "帳戶檔讀不到", &e.to_string()),
                account: String::new(),
                checked: String::new(),
                tiles: Vec::new(),
            })
        }
    };
    Some(
        account_view(&text, file_age_s(&path, now), stale_s).unwrap_or_else(|error| AccountView {
            lamp: Lamp::new(Tone::Warn, "帳戶檔讀不懂", &error),
            account: String::new(),
            checked: String::new(),
            tiles: Vec::new(),
        }),
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    const GOOD: &str = r#"{"schema":1,"broker":"yuanta","account":"****611","branch":"P06",
        "updated_at":"2026-12-03T22:29:04+08:00","ok":true,"error":null,
        "checked_at":"2026-12-03T22:29:04+08:00",
        "numbers":{"equity":123456.0,"available":0.0,"withdrawable":0.0,"initial_margin":35050.0,
        "maintenance_margin":26900.0,"risk_rate":352.8,"open_pnl":456.0,"closed_pnl":-120.0,
        "commission":30.0,"tax":17.0,"balance":123000.0,"margin_call":0.0,"order_margin":0.0},
        "open_lots":0}"#;

    #[test]
    fn test_ac7_numbers_become_four_tiles() {
        let view = account_view(GOOD, Some(10), 900).unwrap();
        assert_eq!(view.lamp.tone, Tone::Ok);
        assert_eq!(
            (view.account.as_str(), view.checked.as_str()),
            ("****611", "22:29:04")
        );
        assert_eq!(view.tiles.len(), 4);
        assert_eq!(view.tiles[0].value, "123,456 元");
        assert!(view.tiles[1].bad, "可用保證金是 0 要標出來");
        assert_eq!(view.tiles[2].value, "0 口");
        assert!(view.tiles[2].sub.contains("-120 元"));
    }

    #[test]
    fn test_ac7_old_or_failed_files_turn_yellow_and_keep_the_last_numbers() {
        assert_eq!(
            account_view(GOOD, Some(901), 900).unwrap().lamp.tone,
            Tone::Warn
        );
        let failed = GOOD.replace(
            r#""ok":true,"error":null"#,
            r#""ok":false,"error":"登入失敗：5 密碼錯誤""#,
        );
        let view = account_view(&failed, Some(10), 900).unwrap();
        assert_eq!(view.lamp.tone, Tone::Warn);
        assert_eq!(view.lamp.detail, "登入失敗：5 密碼錯誤");
        assert_eq!(view.tiles.len(), 4);
        assert!(account_view(&GOOD.replace(r#""schema":1"#, r#""schema":2"#), None, 900).is_err());
    }

    #[test]
    fn test_ac7_money_text() {
        assert_eq!(yuan(0.0), "0 元");
        assert_eq!(yuan(1234567.4), "1,234,567 元");
        assert_eq!(yuan(-120.0), "-120 元");
        assert_eq!(yuan(999.5), "1,000 元");
    }
}
