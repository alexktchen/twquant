//! 守門測試（SPEC A-025 AC13）：桌面程式不能長出交易功能，也不能碰金鑰。機器擋，不靠審查。
//! 另外確認這裡寫死的檔名與記號跟 Python 那一半一字不差。

use std::fs;
use std::path::{Path, PathBuf};

/// `autotrade/desktop/`
fn desktop() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .expect("core 的上一層是 desktop")
        .to_path_buf()
}

fn files_under(dir: &Path, extensions: &[&str], out: &mut Vec<PathBuf>) {
    let entries = fs::read_dir(dir).unwrap_or_else(|e| panic!("讀不到 {}：{e}", dir.display()));
    for entry in entries {
        let path = entry.expect("讀資料夾").path();
        if path.is_dir() {
            files_under(&path, extensions, out);
        } else if path
            .extension()
            .and_then(|ext| ext.to_str())
            .is_some_and(|ext| extensions.contains(&ext))
        {
            out.push(path);
        }
    }
}

/// 會被打包進桌面程式的原始碼：兩個 crate 的 `src/` 與畫面。
fn shipped_sources() -> Vec<(PathBuf, String)> {
    let root = desktop();
    let mut paths = Vec::new();
    files_under(&root.join("core").join("src"), &["rs"], &mut paths);
    files_under(&root.join("src-tauri").join("src"), &["rs"], &mut paths);
    files_under(&root.join("ui"), &["html", "js", "css"], &mut paths);
    assert!(
        paths.len() >= 10,
        "找到的原始碼太少，路徑是不是變了：{paths:?}"
    );
    paths
        .into_iter()
        .map(|path| {
            let text = fs::read_to_string(&path)
                .unwrap_or_else(|e| panic!("讀不到 {}：{e}", path.display()));
            (path, text)
        })
        .collect()
}

#[test]
fn test_ac13_no_trading_commands_or_command_tables_anywhere_in_the_app() {
    // 交易指令的名字（autotrade bus.py、remote.py、control.py）與雲端那三張表。
    // 這個檔自己不在 shipped_sources 裡，所以寫在這裡不會自己擋自己。
    let forbidden = [
        "autotrade_commands",
        "autotrade_requests",
        "autotrade_messages",
        "\"arm\"",
        "'arm'",
        "\"standby\"",
        "'standby'",
        "\"flatten\"",
        "'flatten'",
        "\"resume\"",
        "'resume'",
        "/api/autotrade",
        "write_local_stop",
    ];
    for (path, text) in shipped_sources() {
        for word in forbidden {
            assert!(
                !text.contains(word),
                "{} 裡出現 {word}：桌面程式不能送交易指令（SPEC A-025「不能做的事」）",
                path.display()
            );
        }
    }
}

#[test]
fn test_ac13_the_app_never_reads_secrets() {
    // 金鑰只在 .env 與那兩個環境變數裡；桌面程式連名字都不該出現
    let forbidden = [
        ".env",
        "env_file",
        "dsn_env",
        "TWQUANT_PG_DSN",
        "TWQUANT_SUPABASE_DSN",
        "TELEGRAM",
        "password",
    ];
    for (path, text) in shipped_sources() {
        for word in forbidden {
            assert!(
                !text.contains(word),
                "{} 裡出現 {word}：桌面程式不讀金鑰、不登入資料庫",
                path.display()
            );
        }
    }
}

#[test]
fn test_ac13_no_database_or_http_client_is_linked_in() {
    let root = desktop();
    let forbidden = [
        "postgres",
        "sqlx",
        "rusqlite",
        "diesel",
        "mysql",
        "reqwest",
        "hyper",
        "ureq",
        "isahc",
        "curl",
        "tauri-plugin-http",
        "tauri-plugin-sql",
        "tauri-plugin-shell",
        "tauri-plugin-websocket",
    ];
    for manifest in ["core/Cargo.toml", "src-tauri/Cargo.toml"] {
        let text = fs::read_to_string(root.join(manifest))
            .unwrap_or_else(|e| panic!("讀不到 {manifest}：{e}"));
        let table: toml::Table = text
            .parse()
            .unwrap_or_else(|e| panic!("{manifest} 格式不對：{e}"));
        let mut names: Vec<String> = Vec::new();
        collect_dependency_names(&table, &mut names);
        assert!(
            !names.is_empty(),
            "{manifest} 沒有讀到任何相依套件，檢查是不是壞了"
        );
        for name in &names {
            assert!(
                !forbidden.contains(&name.as_str()),
                "{manifest} 用了 {name}：桌面程式不能帶資料庫或 HTTP 的套件"
            );
        }
    }
}

/// 把 `[dependencies]`、`[build-dependencies]`、`[target.….dependencies]` 裡的套件名字都收出來。
fn collect_dependency_names(table: &toml::Table, out: &mut Vec<String>) {
    for (key, value) in table {
        let Some(inner) = value.as_table() else {
            continue;
        };
        if key.ends_with("dependencies") {
            out.extend(inner.keys().cloned());
        } else {
            collect_dependency_names(inner, out);
        }
    }
}

#[test]
fn test_ac13_the_screen_has_no_remote_scripts_and_only_calls_known_commands() {
    let root = desktop();
    let html = fs::read_to_string(root.join("ui").join("index.html")).expect("ui/index.html");
    assert!(
        !html.contains("http://") && !html.contains("https://"),
        "畫面不能載入外面的東西"
    );
    let script = fs::read_to_string(root.join("ui").join("app.js")).expect("ui/app.js");
    // 畫面能叫的指令就這八個；多一個就要先改規格（set_product 是 AC15：選微台或小台；set_loss_limit 是 AC16：每日虧損上限；set_live_trading 是 AC17：真單送出的開關）
    let allowed = [
        "get_snapshot",
        "start_agent",
        "stop_agent",
        "set_product",
        "set_loss_limit",
        "set_live_trading",
        "set_autostart",
        "open_place",
        "quit_app",
    ];
    let mut rest = script.as_str();
    let mut seen = 0;
    while let Some(at) = rest.find("invoke(") {
        rest = &rest[at + "invoke(".len()..];
        let name: String = rest
            .trim_start_matches(['"', '\''])
            .chars()
            .take_while(|c| c.is_ascii_alphanumeric() || *c == '_')
            .collect();
        assert!(
            allowed.contains(&name.as_str()),
            "畫面呼叫了清單外的指令：{name:?}"
        );
        seen += 1;
    }
    assert!(seen >= 4, "只找到 {seen} 個指令呼叫，檢查是不是壞了");
    let rust =
        fs::read_to_string(root.join("src-tauri").join("src").join("app.rs")).expect("app.rs");
    for name in allowed {
        assert!(
            rust.contains(&format!("fn {name}(")),
            "app.rs 少了指令 {name}"
        );
    }
    assert_eq!(
        rust.matches("#[tauri::command]").count(),
        allowed.len(),
        "app.rs 的指令數目跟清單不一樣"
    );
}

#[test]
fn test_ac4_file_names_and_marks_match_the_python_side_word_for_word() {
    use shell_core::names;
    let python = desktop()
        .parent()
        .expect("desktop 的上一層是 autotrade")
        .join("src")
        .join("autotrade");
    let read = |file: &str| {
        fs::read_to_string(python.join(file))
            .unwrap_or_else(|e| panic!("讀不到 autotrade/src/autotrade/{file}：{e}"))
    };
    let expect = [
        ("cli.py", format!("AGENT_LOG = \"{}\"", names::AGENT_LOG)),
        (
            "jobs.py",
            format!("STATUS_NAME = \"{}\"", names::STATUS_NAME),
        ),
        ("jobs.py", format!("TICKS_NAME = \"{}\"", names::TICKS_NAME)),
        (
            "account.py",
            format!("ACCOUNT_NAME = \"{}\"", names::ACCOUNT_NAME),
        ),
        ("jobs.py", format!("HEADLINE = \"{}\"", names::HEADLINE)),
        (
            "control.py",
            format!("HEARTBEAT_NAME = \"{}\"", names::HEARTBEAT_NAME),
        ),
        (
            "control.py",
            format!("INBOX_NAME = \"{}\"", names::INBOX_NAME),
        ),
        (
            "agent.py",
            format!("WATCHDOG_DIR = \"{}\"", names::WATCHDOG_DIR),
        ),
        ("cli.py", format!("\"{}\", help=", names::LAUNCH_COMMAND)),
        (
            "cli.py",
            format!("\"{}\", type=Path", names::LAUNCH_FILE_FLAG),
        ),
        ("tickrelay.py", names::WARN_MARK.to_string()),
        ("agent.py", names::TROUBLE_MARKS[0].to_string()),
        ("agent.py", names::TROUBLE_MARKS[1].to_string()),
        ("engine.py", names::REMOTE_MARK.to_string()),
    ];
    for (file, needle) in expect {
        assert!(
            read(file).contains(&needle),
            "autotrade/src/autotrade/{file} 裡找不到 {needle:?}：兩邊約好的名字對不起來了"
        );
    }
}

#[test]
fn test_ac1_every_number_lives_in_defaults_toml_with_a_comment() {
    let text = fs::read_to_string(desktop().join("defaults.toml")).expect("defaults.toml");
    let table: toml::Table = text.parse().expect("defaults.toml 的格式");
    assert!(table.len() >= 20, "defaults.toml 的項目變少了？");
    // 兩個 crate 的 Cargo.toml、tauri 的設定都不該藏門檻；這裡只確認預設值檔讀得進來、沒有巢狀（好蓋掉）
    assert!(
        table.values().all(|v| !v.is_table()),
        "defaults.toml 不要有巢狀的段落"
    );
    shell_core::settings::Settings::load(None).expect("預設值要讀得進來");
}
