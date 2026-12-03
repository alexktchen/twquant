//! 交易商品：微台或小台（AC15，D-234）。
//!
//! 微台＝照交易程式的 `launch.toml` 原樣開，跟沒有這個功能時一模一樣。
//! 小台＝用使用者現有的交易設定檔（微台那一份）產生一份小台版——只換商品代號、每點金額、手續費、
//! 通知裡的名字，其他（風控、時間、策略參數）完全照抄——再產生一份指向它的啟動設定檔，用 `launch --file` 開。
//! 兩個產生的檔每次都重寫，使用者改的永遠是原本那兩份。

use std::fs;
use std::path::{Path, PathBuf};

use serde::Serialize;

use crate::settings::Settings;

/// 選了哪一個。
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
pub enum Product {
    /// 微型臺指（交易設定檔原本的那一個）
    Micro,
    /// 小型臺指
    Mini,
}

/// 記住選擇的那個檔裡的項目名稱。
const CHOICE_KEY: &str = "product";

impl Product {
    /// 畫面與記住的檔裡用的名字。
    pub fn label(self) -> &'static str {
        match self {
            Product::Micro => "微台",
            Product::Mini => "小台",
        }
    }

    /// 從名字認回來。
    pub fn from_label(text: &str) -> Result<Product, String> {
        match text.trim() {
            "微台" => Ok(Product::Micro),
            "小台" => Ok(Product::Mini),
            other => Err(format!(
                "不認得的交易商品：{other:?}（只能是「微台」或「小台」）"
            )),
        }
    }
}

/// 讀記住的選擇。沒有這個檔＝還沒選過，用預設值。檔案在但讀不懂就講出來，不猜。
pub fn read_choice(text: Option<&str>, default: Product) -> Result<Product, String> {
    let Some(text) = text else {
        return Ok(default);
    };
    let table: toml::Table = text
        .parse()
        .map_err(|e| format!("記住的交易商品格式不對：{e}"))?;
    match table.get(CHOICE_KEY).and_then(toml::Value::as_str) {
        Some(label) => Product::from_label(label),
        None => Err(format!("記住的交易商品少了 {CHOICE_KEY}")),
    }
}

/// 要寫進記住選擇那個檔的內容。
pub fn choice_text(product: Product) -> String {
    format!(
        "# 桌面程式「twquant 交易程式」記住的交易商品（在畫面上選的）。\n{CHOICE_KEY} = \"{}\"\n",
        product.label()
    )
}

fn header(source: &Path) -> String {
    format!(
        "# 這個檔是桌面程式「twquant 交易程式」選了小台時自動產生的，每次開交易程式前都會重寫。\n\
         # 不要改這裡：要改請改 {}\n\n",
        source.display()
    )
}

fn table_mut<'a>(table: &'a mut toml::Table, name: &str) -> Option<&'a mut toml::Table> {
    table.get_mut(name).and_then(toml::Value::as_table_mut)
}

/// 由微台的交易設定檔產生小台版的內容。原本那份不是微台的話不換（不知道怎麼換才對）。
pub fn mini_config(base_text: &str, source: &Path, settings: &Settings) -> Result<String, String> {
    let mut table: toml::Table = base_text.parse().map_err(|e| format!("格式不對：{e}"))?;
    let contract = table_mut(&mut table, "contract").ok_or("沒有 [contract] 這一段")?;
    let symbol = contract
        .get("symbol")
        .and_then(toml::Value::as_str)
        .ok_or("[contract] 少了 symbol")?;
    if symbol != settings.micro_symbol {
        return Err(format!(
            "商品是 {symbol}，不是微台（{}）：桌面程式只會從微台的設定換成小台",
            settings.micro_symbol
        ));
    }
    contract.insert("symbol".into(), settings.mini_symbol.clone().into());
    contract.insert("point_value".into(), settings.mini_point_value.into());
    contract.insert("commission_twd".into(), settings.mini_commission_twd.into());
    if let Some(notify) = table_mut(&mut table, "notify") {
        notify.insert("name".into(), Product::Mini.label().into());
    }
    let body = toml::to_string(&table).map_err(|e| format!("寫不出小台版：{e}"))?;
    Ok(header(source) + &body)
}

/// 由使用者的啟動設定檔產生一份只把交易設定檔換成小台版的。其他項目原樣照抄，
/// 而且產生的檔跟原本的放同一個資料夾，裡面的相對路徑意思不變。
pub fn mini_launch(base_text: &str, source: &Path, config: &Path) -> Result<String, String> {
    let mut table: toml::Table = base_text.parse().map_err(|e| format!("格式不對：{e}"))?;
    table.insert("config".into(), config.display().to_string().into());
    let body = toml::to_string(&table).map_err(|e| format!("寫不出小台版：{e}"))?;
    Ok(header(source) + &body)
}

/// 內容不一樣才寫（每幾秒會叫一次，不要一直重寫）。
fn write_if_changed(path: &Path, text: &str) -> Result<(), String> {
    if fs::read_to_string(path).ok().as_deref() == Some(text) {
        return Ok(());
    }
    fs::write(path, text).map_err(|e| format!("寫不了 {}：{e}", path.display()))
}

/// 選了小台：把兩個檔準備好，回傳要交給交易程式的啟動設定檔。
/// `launch_file`＝使用者的 launch.toml，`config`＝它指到的交易設定檔。
pub fn prepare_mini(
    launch_file: &Path,
    config: &Path,
    settings: &Settings,
) -> Result<PathBuf, String> {
    let read = |path: &Path| {
        fs::read_to_string(path).map_err(|e| format!("讀不到 {}（{e}）", path.display()))
    };
    let mini_config_path = config.with_file_name(&settings.mini_config_file);
    let config_text = mini_config(&read(config)?, config, settings)
        .map_err(|e| format!("交易設定檔 {}：{e}", config.display()))?;
    write_if_changed(&mini_config_path, &config_text)?;
    let mini_launch_path = launch_file.with_file_name(&settings.mini_launch_file);
    let launch_text = mini_launch(&read(launch_file)?, launch_file, &mini_config_path)
        .map_err(|e| format!("啟動設定檔 {}：{e}", launch_file.display()))?;
    write_if_changed(&mini_launch_path, &launch_text)?;
    Ok(mini_launch_path)
}

#[cfg(test)]
mod tests {
    use super::*;

    const BASE: &str = "# 微台（TMF）模擬用設定\nmode = \"sim\"\n\n[contract]\nsymbol = \"TMF\"\npoint_value = 10.0\ncommission_twd = 15.0\ntax_rate = 0.00002\n\n[risk]\nmax_position = 1\nentry_start = \"08:45:00\"\n\n[session]\nstart = \"08:45:00\"\nend = \"13:45:00\"\n\n[notify]\nchannel = \"telegram\"\nname = \"微台\"\nkinds = [\"fill\", \"halt\"]\n";

    fn settings() -> Settings {
        Settings::load(None).unwrap()
    }

    fn parsed(text: &str) -> toml::Table {
        text.parse().expect("產生的檔要讀得回來")
    }

    #[test]
    fn test_ac15_labels_round_trip_and_unknown_is_refused() {
        for product in [Product::Micro, Product::Mini] {
            assert_eq!(Product::from_label(product.label()), Ok(product));
            let text = choice_text(product);
            assert_eq!(read_choice(Some(&text), Product::Micro), Ok(product));
        }
        assert!(Product::from_label("大台").unwrap_err().contains("大台"));
    }

    #[test]
    fn test_ac15_no_choice_yet_means_the_default_and_a_bad_file_is_not_guessed() {
        assert_eq!(read_choice(None, Product::Micro), Ok(Product::Micro));
        assert!(read_choice(Some("product = \"小台\n"), Product::Micro).is_err());
        assert!(read_choice(Some("other = 1\n"), Product::Micro)
            .unwrap_err()
            .contains("product"));
        assert!(read_choice(Some("product = \"大台\"\n"), Product::Micro).is_err());
    }

    #[test]
    fn test_ac15_default_product_is_micro() {
        assert_eq!(
            Product::from_label(&settings().product_default),
            Ok(Product::Micro)
        );
    }

    #[test]
    fn test_ac15_mini_config_changes_only_the_contract_and_the_name() {
        let s = settings();
        let text = mini_config(BASE, Path::new("configs/tmf_sim.toml"), &s).unwrap();
        assert!(text.starts_with("# 這個檔是桌面程式"), "{text}");
        assert!(
            text.contains("configs/tmf_sim.toml"),
            "要講清楚原本是哪一份"
        );
        let out = parsed(&text);
        let base = parsed(BASE);
        let contract = out["contract"].as_table().unwrap();
        assert_eq!(contract["symbol"].as_str(), Some("MXF"));
        assert_eq!(contract["point_value"].as_float(), Some(50.0));
        assert_eq!(contract["commission_twd"].as_float(), Some(30.0));
        assert_eq!(contract["tax_rate"], base["contract"]["tax_rate"]);
        assert_eq!(out["notify"]["name"].as_str(), Some("小台"));
        assert_eq!(out["notify"]["kinds"], base["notify"]["kinds"]);
        for same in ["mode", "risk", "session"] {
            assert_eq!(out[same], base[same], "{same} 要原樣照抄");
        }
        assert_eq!(out.len(), base.len(), "不能多也不能少段落");
    }

    #[test]
    fn test_ac15_mini_config_refuses_what_it_does_not_understand() {
        let s = settings();
        let src = Path::new("x.toml");
        let other = BASE.replace("symbol = \"TMF\"", "symbol = \"TXF\"");
        assert!(mini_config(&other, src, &s).unwrap_err().contains("TXF"));
        assert!(mini_config("mode = \"sim\"\n", src, &s)
            .unwrap_err()
            .contains("[contract]"));
        assert!(mini_config("[contract]\npoint_value = 10.0\n", src, &s)
            .unwrap_err()
            .contains("symbol"));
        assert!(mini_config("[contract", src, &s).is_err());
    }

    #[test]
    fn test_ac15_mini_launch_points_at_the_mini_config_and_keeps_everything_else() {
        let base = "config = \"configs/tmf_sim.toml\"\ndir = \"D:/data/agent\"\nstrategy = \"momentum\"\nbell_port = 5432\nnotify = \"send\"\n";
        let config = std::env::temp_dir().join("configs").join("mini.toml");
        let text = mini_launch(base, Path::new("launch.toml"), &config).unwrap();
        let out = parsed(&text);
        let before = parsed(base);
        assert_eq!(
            out["config"].as_str(),
            Some(config.display().to_string().as_str())
        );
        for key in ["dir", "strategy", "bell_port", "notify"] {
            assert_eq!(out[key], before[key], "{key} 要原樣照抄");
        }
        assert_eq!(out.len(), before.len());
    }

    #[test]
    fn test_ac15_prepare_mini_writes_both_files_next_to_the_originals() {
        let s = settings();
        let dir = std::env::temp_dir().join(format!("product-prepare-{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(dir.join("configs")).unwrap();
        let config = dir.join("configs").join("tmf_sim.toml");
        let launch = dir.join("launch.toml");
        fs::write(&config, BASE).unwrap();
        fs::write(&launch, "config = \"configs/tmf_sim.toml\"\ndir = \"d\"\n").unwrap();

        let made = prepare_mini(&launch, &config, &s).unwrap();
        assert_eq!(made, dir.join(&s.mini_launch_file));
        let mini_config_path = dir.join("configs").join(&s.mini_config_file);
        let launch_out = parsed(&fs::read_to_string(&made).unwrap());
        assert_eq!(
            launch_out["config"].as_str(),
            Some(mini_config_path.display().to_string().as_str())
        );
        let config_out = parsed(&fs::read_to_string(&mini_config_path).unwrap());
        assert_eq!(config_out["contract"]["symbol"].as_str(), Some("MXF"));
        // 原本那兩份一個字都沒動
        assert_eq!(fs::read_to_string(&config).unwrap(), BASE);

        // 使用者改了原本的設定：下一次準備時跟著變
        fs::write(
            &config,
            BASE.replace("max_position = 1", "max_position = 2"),
        )
        .unwrap();
        prepare_mini(&launch, &config, &s).unwrap();
        let config_out = parsed(&fs::read_to_string(&mini_config_path).unwrap());
        assert_eq!(config_out["risk"]["max_position"].as_integer(), Some(2));

        // 原本的交易設定檔讀不到：講出是哪一個檔
        fs::remove_file(&config).unwrap();
        assert!(prepare_mini(&launch, &config, &s)
            .unwrap_err()
            .contains("tmf_sim.toml"));
        let _ = fs::remove_dir_all(&dir);
    }
}
