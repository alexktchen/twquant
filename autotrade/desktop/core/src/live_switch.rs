//! 真單送出的開關（AC17，D-238）：在桌面程式上手動打開才會送真的委託到元大。
//!
//! 開關記在交易程式的啟動設定檔 `launch.toml`：打開＝加一行 `live_config = "configs/tmf_live.toml"`，
//! agent 每天就多開一支真單交易程式；關掉＝拿掉那一行，只跑模擬。只動那一行，其他字與註解不動；
//! 改完再讀一次，確認開關的狀態對了才寫。

use std::fs;
use std::path::Path;

/// 啟動設定檔裡的項目名稱（`autotrade/cli.py` 的 `LAUNCH_PATHS` 裡的 `live_config`）。
pub const KEY: &str = "live_config";

fn is_key_line(line: &str) -> bool {
    let t = line.trim_start();
    t.starts_with(KEY) && t[KEY.len()..].trim_start().starts_with('=')
}

/// 啟動設定檔現在有沒有打開真單。
pub fn is_on(text: &str) -> Result<bool, String> {
    let table: toml::Table = text
        .parse()
        .map_err(|e| format!("啟動設定檔格式不對：{e}"))?;
    Ok(table.contains_key(KEY))
}

/// 打開或關掉真單，回傳改好的整份啟動設定檔。`live_config` 是要寫進去的真單設定檔路徑（相對於啟動設定檔）。
pub fn set_on(text: &str, on: bool, live_config: &str) -> Result<String, String> {
    let mut lines: Vec<String> = text
        .split('\n')
        .filter(|line| !is_key_line(line))
        .map(str::to_string)
        .collect();
    if on {
        while lines.last().is_some_and(|line| line.trim().is_empty()) {
            lines.pop();
        }
        lines.push(format!(
            "{KEY} = \"{}\"   # 真單送出：在桌面程式上打開的（關掉會拿掉這一行）",
            live_config.replace('\\', "/")
        ));
        lines.push(String::new());
    }
    let result = lines.join("\n");
    if is_on(&result)? != on {
        return Err("改完讀回來開關不對：沒有寫".to_string());
    }
    Ok(result)
}

/// 改啟動設定檔（內容不變就不寫）。
pub fn write_on(launch: &Path, on: bool, live_config: &str) -> Result<(), String> {
    let text = fs::read_to_string(launch)
        .map_err(|e| format!("讀不到啟動設定檔 {}：{e}", launch.display()))?;
    let updated = set_on(&text, on, live_config)?;
    if updated != text {
        fs::write(launch, updated)
            .map_err(|e| format!("寫不了啟動設定檔 {}：{e}", launch.display()))?;
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    const BASE: &str = "# 這台電腦的啟動設定\nconfig = \"configs/tmf_sim.toml\"\ndir = \"D:/data\"\nquote_exe = \"quote/twquant-quote.exe\"   # 元大行情\n";

    #[test]
    fn test_ac17_on_adds_one_line_and_off_takes_it_away() {
        assert!(!is_on(BASE).unwrap());
        let on = set_on(BASE, true, "configs/tmf_live.toml").unwrap();
        assert!(is_on(&on).unwrap());
        assert!(on.starts_with(BASE.trim_end()));
        assert_eq!(on.matches(KEY).count(), 1);
        let again = set_on(&on, true, "configs/tmf_live.toml").unwrap();
        assert_eq!(again, on); // 已經開著：不變
        let off = set_on(&on, false, "configs/tmf_live.toml").unwrap();
        assert!(!is_on(&off).unwrap());
        assert!(off.contains("quote_exe = \"quote/twquant-quote.exe\"   # 元大行情"));
    }

    #[test]
    fn test_ac17_a_broken_launch_file_is_refused() {
        assert!(set_on("config = ", true, "configs/tmf_live.toml").is_err());
    }
}
