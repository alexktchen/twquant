//! 每日虧損上限（AC16，D-237）：在桌面程式上輸入，寫進交易設定檔 `[risk]` 的 `daily_loss_limit_twd`。
//!
//! 只動那一行：檔裡其他的字、註解、順序都不變（逐行改，不整份重排）。已經有那一行就換掉；
//! 只有註解掉的佔位行（`# daily_loss_limit_twd = …`）就換成真的一行；都沒有就接在 `[risk]` 下面。
//! 改完再讀一次確認讀得回同一個數字，讀不回來就不寫。

use std::fs;
use std::path::Path;

/// 設定檔裡的項目名稱（`autotrade/config.py` 的 `RiskConfig.daily_loss_limit_twd`）。
pub const KEY: &str = "daily_loss_limit_twd";
const SECTION: &str = "[risk]";

/// 讀設定檔裡的每日虧損上限；沒設回 None。
pub fn read_limit(text: &str) -> Result<Option<f64>, String> {
    let table: toml::Table = text
        .parse()
        .map_err(|e| format!("交易設定檔格式不對：{e}"))?;
    let Some(risk) = table.get("risk").and_then(toml::Value::as_table) else {
        return Err("交易設定檔沒有 [risk]".to_string());
    };
    match risk.get(KEY) {
        None => Ok(None),
        Some(value) => value
            .as_float()
            .or_else(|| value.as_integer().map(|n| n as f64))
            .map(Some)
            .ok_or_else(|| format!("[risk] {KEY} 不是數字：{value}")),
    }
}

fn section_of(line: &str) -> Option<&str> {
    let t = line.trim();
    (t.starts_with('[') && t.ends_with(']')).then_some(t)
}

/// 把 `[risk]` 的每日虧損上限改成 value（元，整數），回傳改好的整份內容。
pub fn set_limit(text: &str, value: i64, max: i64) -> Result<String, String> {
    if value <= 0 || value > max {
        return Err(format!("每日虧損上限要在 1～{max} 元之間，拿到 {value}"));
    }
    let new_line = format!("{KEY} = {value}.0   # 每日虧損上限（元）：在桌面程式上設定的");
    let lines: Vec<&str> = text.split('\n').collect();
    let mut out: Vec<String> = Vec::with_capacity(lines.len() + 1);
    let mut in_risk = false;
    let mut risk_header: Option<usize> = None;
    let mut done = false;
    let mut placeholder: Option<usize> = None;
    for line in &lines {
        if let Some(section) = section_of(line) {
            in_risk = section == SECTION;
            if in_risk {
                risk_header = Some(out.len());
            }
        } else if in_risk && !done {
            let t = line.trim_start();
            if t.starts_with(KEY) && t[KEY.len()..].trim_start().starts_with('=') {
                out.push(new_line.clone());
                done = true;
                continue;
            }
            if placeholder.is_none()
                && t.starts_with('#')
                && t.trim_start_matches('#').trim_start().starts_with(KEY)
            {
                placeholder = Some(out.len());
            }
        }
        out.push((*line).to_string());
    }
    if !done {
        match (placeholder, risk_header) {
            (Some(at), _) => out[at] = new_line,
            (None, Some(at)) => out.insert(at + 1, new_line),
            (None, None) => return Err("交易設定檔沒有 [risk]".to_string()),
        }
    }
    let result = out.join("\n");
    match read_limit(&result)? {
        Some(read) if read == value as f64 => Ok(result),
        other => Err(format!("改完讀回來是 {other:?}，不是 {value}：沒有寫")),
    }
}

/// 改設定檔裡的每日虧損上限（內容不變就不寫）。
pub fn write_limit(config: &Path, value: i64, max: i64) -> Result<(), String> {
    let text = fs::read_to_string(config)
        .map_err(|e| format!("讀不到交易設定檔 {}：{e}", config.display()))?;
    let updated = set_limit(&text, value, max)?;
    if updated != text {
        fs::write(config, updated)
            .map_err(|e| format!("寫不了交易設定檔 {}：{e}", config.display()))?;
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    const BASE: &str = "mode = \"sim\"\n\n[risk]\nmin_position = 0\n# daily_loss_limit_twd = 待使用者決定\nmax_orders_per_minute = 10\n\n[session]\nstart = \"08:45:00\"\n";

    #[test]
    fn test_ac16_the_placeholder_line_becomes_the_real_one_and_nothing_else_moves() {
        let out = set_limit(BASE, 5000, 200_000).unwrap();
        assert_eq!(read_limit(&out).unwrap(), Some(5000.0));
        assert!(out.contains("min_position = 0\ndaily_loss_limit_twd = 5000.0"));
        assert!(out.contains("max_orders_per_minute = 10\n\n[session]\nstart = \"08:45:00\"\n"));
        assert_eq!(out.lines().count(), BASE.lines().count());
    }

    #[test]
    fn test_ac16_an_existing_value_is_replaced_and_a_missing_one_is_added_under_risk() {
        let once = set_limit(BASE, 5000, 200_000).unwrap();
        let twice = set_limit(&once, 8000, 200_000).unwrap();
        assert_eq!(read_limit(&twice).unwrap(), Some(8000.0));
        assert_eq!(twice.matches(KEY).count(), 1);
        let bare = "[risk]\nmin_position = 0\n";
        let added = set_limit(bare, 3000, 200_000).unwrap();
        assert!(added.starts_with("[risk]\ndaily_loss_limit_twd = 3000.0"));
    }

    #[test]
    fn test_ac16_out_of_range_or_no_risk_section_is_refused() {
        assert!(set_limit(BASE, 0, 200_000).is_err());
        assert!(set_limit(BASE, 300_000, 200_000).is_err());
        assert!(set_limit("[session]\n", 5000, 200_000).is_err());
        // [session] 裡同名的字不算
        let other = "[session]\ndaily_loss_limit_twd = 1.0\n[risk]\nx = 1\n";
        let out = set_limit(other, 5000, 200_000).unwrap();
        assert_eq!(read_limit(&out).unwrap(), Some(5000.0));
    }

    #[test]
    fn test_ac16_not_set_reads_as_none() {
        assert_eq!(read_limit(BASE).unwrap(), None);
        assert!(read_limit("[risk]\ndaily_loss_limit_twd = \"x\"\n").is_err());
    }
}
