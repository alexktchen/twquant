//! 視窗、系統匣、Windows 通知、開機自動啟動，以及每秒一輪的背景迴圈。
//!
//! 這裡沒有任何交易按鈕：畫面能叫的指令就下面七個，全部只跟「交易程式這支程序」與這個視窗有關；
//! 唯一碰到交易設定的是選微台或小台（AC15，D-234）。
//! 開始／停止自動交易、緊急停止、平倉都在網站上（SPEC A-025「不能做的事」）。

use std::path::PathBuf;
use std::process::Command;
use std::sync::{Arc, Mutex, MutexGuard};
use std::time::Duration;

use shell_core::alerts::Toast;
use shell_core::clock::unix_now;
use shell_core::icon::{dot_rgba, tone_rgb};
use shell_core::logtail::Kind;
use shell_core::product::{choice_text, read_choice, Product};
use shell_core::settings::Settings;
use shell_core::shell::Shell;
use shell_core::status::Tone;
use shell_core::view::Snapshot;
use tauri::image::Image;
use tauri::menu::{Menu, MenuItem};
use tauri::tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent};
use tauri::{AppHandle, Emitter, Manager, State, WindowEvent};
use tauri_plugin_autostart::{MacosLauncher, ManagerExt as _};
use tauri_plugin_notification::NotificationExt as _;

use crate::winproc::{NetProbe, WinHost};

/// 開機自動啟動帶起來的那一次會多這個參數：不跳視窗，直接待在右下角。
pub const AUTOSTART_FLAG: &str = "--autostart";
/// 這個程式自己的資料夾（在 %APPDATA% 底下）：設定檔、交易程式印的東西、第一次執行的記號。
const OWN_FOLDER: &str = "twquant-desktop";
const SETTINGS_FILE: &str = "settings.toml";
const CONSOLE_LOG: &str = "agent-console.log";
const FIRST_RUN_MARK: &str = "first-run-done";
/// 記住使用者選的交易商品（微台／小台）
const PRODUCT_FILE: &str = "product.toml";
const MAIN_WINDOW: &str = "main";
const TRAY_ID: &str = "main";
const TRAY_ICON_SIZE: u32 = 32;
const APP_NAME: &str = "twquant 交易程式";

struct Inner {
    shell: Shell,
    host: WinHost,
    probe: NetProbe,
    snapshot: Option<Snapshot>,
    quitting: bool,
    told_hidden: bool,
}

type Shared = Arc<Mutex<Inner>>;

fn lock(shared: &Shared) -> MutexGuard<'_, Inner> {
    // 另一條執行緒在拿著鎖的時候出事的話，資料還是可以用：寧可繼續顧著交易程式，也不要整個程式跟著倒
    shared
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner())
}

fn own_folder() -> Option<PathBuf> {
    std::env::var_os("APPDATA").map(|base| PathBuf::from(base).join(OWN_FOLDER))
}

fn show_main(app: &AppHandle) {
    if let Some(window) = app.get_webview_window(MAIN_WINDOW) {
        // 叫不出視窗不影響顧著交易程式；圖示還在，可以再點一次
        let _ = window.show();
        let _ = window.unminimize();
        let _ = window.set_focus();
    }
}

fn dot(tone: Tone) -> Image<'static> {
    Image::new_owned(
        dot_rgba(TRAY_ICON_SIZE, tone_rgb(tone)),
        TRAY_ICON_SIZE,
        TRAY_ICON_SIZE,
    )
}

fn notify(app: &AppHandle, toast: &Toast) -> Result<(), String> {
    app.notification()
        .builder()
        .title(&toast.title)
        .body(&toast.body)
        .show()
        .map_err(|e| e.to_string())
}

fn open_with_explorer(target: &str) -> Result<(), String> {
    Command::new("explorer.exe")
        .arg(target)
        .spawn()
        .map(|_| ())
        .map_err(|e| format!("打不開 {target}：{e}"))
}

/// 一輪：看交易程式、讀檔、檢查。回傳（給畫面的東西、要跳的通知、可以離開了嗎）。
fn step(shared: &Shared, autostart: Option<bool>) -> (Snapshot, Vec<Toast>, bool) {
    let mut guard = lock(shared);
    let inner = &mut *guard;
    let now = unix_now();
    inner.shell.set_autostart(autostart);
    // 交易程式的位置可能變了（例：剛裝好）：開它之前用最新找到的
    inner.host.exe = inner.shell.located().exe.clone();
    let out = inner.shell.step(&mut inner.host, &mut inner.probe, now);
    inner.snapshot = Some(out.snapshot.clone());
    let done = inner.quitting && inner.shell.settled();
    (out.snapshot, out.toasts, done)
}

fn background(app: AppHandle, shared: Shared, tick: Duration) {
    let mut shown_tone: Option<Tone> = None;
    let mut shown_tip = String::new();
    let mut notify_problem: Option<String> = None;
    loop {
        let autostart = app.autolaunch().is_enabled().ok();
        let (snapshot, toasts, done) = step(&shared, autostart);
        // 畫面沒開著的時候送不到，沒關係：它打開時會自己來要一份
        let _ = app.emit("snapshot", &snapshot);
        if let Some(tray) = app.tray_by_id(TRAY_ID) {
            let tip = format!("{APP_NAME}：{}", snapshot.lamp.label);
            if shown_tone != Some(snapshot.lamp.tone) {
                // 換圖示失敗只是顏色沒換，提示文字與視窗裡的燈還是對的
                let _ = tray.set_icon(Some(dot(snapshot.lamp.tone)));
                shown_tone = Some(snapshot.lamp.tone);
            }
            if shown_tip != tip {
                let _ = tray.set_tooltip(Some(tip.as_str()));
                shown_tip = tip;
            }
        }
        for toast in &toasts {
            if let Err(error) = notify(&app, toast) {
                // Windows 的通知發不出去：改寫進畫面的紀錄，同一個原因只寫一次
                if notify_problem.as_deref() != Some(error.as_str()) {
                    let text = format!(
                        "Windows 通知發不出去（{error}）。本來要通知：{}",
                        toast.title
                    );
                    lock(&shared).shell.note(Kind::Warn, &text, unix_now());
                    notify_problem = Some(error);
                }
            }
        }
        if done {
            app.exit(0);
            return;
        }
        std::thread::sleep(tick);
    }
}

#[tauri::command]
fn get_snapshot(state: State<'_, Shared>) -> Option<Snapshot> {
    lock(&state).snapshot.clone()
}

#[tauri::command]
fn start_agent(state: State<'_, Shared>) {
    lock(&state).shell.start();
}

#[tauri::command]
fn stop_agent(state: State<'_, Shared>) {
    let mut guard = lock(&state);
    let inner = &mut *guard;
    inner.shell.stop(&mut inner.host, unix_now());
}

/// 換交易商品（微台／小台）：先記到檔案，再告訴主流程（交易程式在跑就請它收尾、照新的重開）。
#[tauri::command]
fn set_product(state: State<'_, Shared>, product: String) -> Result<String, String> {
    let product = Product::from_label(&product)?;
    let folder = own_folder().ok_or("不知道要記在哪：這台電腦沒有 APPDATA 這個環境變數")?;
    let file = folder.join(PRODUCT_FILE);
    std::fs::create_dir_all(&folder)
        .and_then(|()| std::fs::write(&file, choice_text(product)))
        .map_err(|e| format!("記不住選擇（寫不了 {}）：{e}", file.display()))?;
    let mut guard = lock(&state);
    let inner = &mut *guard;
    inner
        .shell
        .set_product(product, &mut inner.host, unix_now());
    Ok(product.label().to_string())
}

/// 改每日虧損上限（AC16）：寫進交易設定檔，交易程式在跑就請它照新的重開。回傳寫進去的數字。
#[tauri::command]
fn set_loss_limit(state: State<'_, Shared>, value: i64) -> Result<i64, String> {
    let mut guard = lock(&state);
    let inner = &mut *guard;
    inner
        .shell
        .set_loss_limit(value, &mut inner.host, unix_now())?;
    Ok(value)
}

/// 打開或關掉真單送出（AC17）：改啟動設定檔，交易程式在跑就請它照新的重開。回傳現在的狀態。
#[tauri::command]
fn set_live_trading(state: State<'_, Shared>, on: bool) -> Result<bool, String> {
    let mut guard = lock(&state);
    let inner = &mut *guard;
    inner
        .shell
        .set_live_trading(on, &mut inner.host, unix_now())?;
    Ok(inner.shell.live_trading())
}

#[tauri::command]
fn set_autostart(app: AppHandle, on: bool) -> Result<bool, String> {
    let manager = app.autolaunch();
    let changed = if on {
        manager.enable()
    } else {
        manager.disable()
    };
    changed.map_err(|e| format!("改不了開機自動啟動：{e}"))?;
    manager
        .is_enabled()
        .map_err(|e| format!("讀不到開機自動啟動的設定：{e}"))
}

#[tauri::command]
fn open_place(state: State<'_, Shared>, which: String) -> Result<(), String> {
    let target = {
        let guard = lock(&state);
        let located = guard.shell.located();
        match which.as_str() {
            "data" => located
                .data_dir()
                .map(|dir| dir.display().to_string())
                .ok_or_else(|| "還不知道紀錄資料夾在哪（啟動設定檔讀不到）".to_string())?,
            "install" => located
                .exe
                .parent()
                .map(|dir| dir.display().to_string())
                .ok_or_else(|| "不知道交易程式裝在哪".to_string())?,
            "website" => guard.shell.settings().website_url.clone(),
            other => return Err(format!("不認得要打開的東西：{other}")),
        }
    };
    open_with_explorer(&target)
}

#[tauri::command]
fn quit_app(state: State<'_, Shared>) {
    let mut guard = lock(&state);
    let inner = &mut *guard;
    inner.shell.stop(&mut inner.host, unix_now());
    inner.quitting = true; // 背景迴圈看到交易程式收尾完了就離開
}

fn build_tray(app: &AppHandle) -> tauri::Result<()> {
    let show = MenuItem::with_id(app, "show", "打開視窗", true, None::<&str>)?;
    let site = MenuItem::with_id(app, "site", "打開交易網站", true, None::<&str>)?;
    let quit = MenuItem::with_id(app, "quit", "結束…", true, None::<&str>)?;
    let menu = Menu::with_items(app, &[&show, &site, &quit])?;
    TrayIconBuilder::with_id(TRAY_ID)
        .icon(dot(Tone::Off))
        .tooltip(APP_NAME)
        .menu(&menu)
        .show_menu_on_left_click(false)
        .on_menu_event(|app, event| match event.id.as_ref() {
            "show" => show_main(app),
            "site" => {
                let url = lock(&app.state::<Shared>())
                    .shell
                    .settings()
                    .website_url
                    .clone();
                if let Err(error) = open_with_explorer(&url) {
                    lock(&app.state::<Shared>())
                        .shell
                        .note(Kind::Warn, &error, unix_now());
                }
            }
            "quit" => {
                // 結束會把交易程式一起關掉：到視窗裡再確認一次
                show_main(app);
                let _ = app.emit("ask-quit", ());
            }
            _ => {}
        })
        .on_tray_icon_event(|tray, event| {
            if let TrayIconEvent::Click {
                button: MouseButton::Left,
                button_state: MouseButtonState::Up,
                ..
            } = event
            {
                show_main(tray.app_handle());
            }
        })
        .build(app)?;
    Ok(())
}

/// 第一次執行：照設定把開機自動啟動打開一次。之後照使用者在畫面上選的，不再自己動。
fn first_run(app: &AppHandle, folder: Option<&PathBuf>, enable: bool) -> Option<String> {
    let mark = folder?.join(FIRST_RUN_MARK);
    if mark.exists() {
        return None;
    }
    let mut problem = None;
    if enable {
        if let Err(e) = app.autolaunch().enable() {
            problem = Some(format!("第一次執行想打開開機自動啟動，但是沒成功：{e}"));
        }
    }
    if let Some(parent) = mark.parent() {
        if let Err(e) = std::fs::create_dir_all(parent).and_then(|()| std::fs::write(&mark, b"")) {
            problem = Some(format!("寫不了 {}：{e}", mark.display()));
        }
    }
    problem
}

fn setup(app: &AppHandle, autostarted: bool) -> tauri::Result<()> {
    let folder = own_folder();
    let user_text = folder
        .as_ref()
        .and_then(|dir| std::fs::read_to_string(dir.join(SETTINGS_FILE)).ok());
    let (settings, settings_error) = match Settings::load(user_text.as_deref()) {
        Ok(settings) => (settings, None),
        Err(error) => (
            Settings::load(None).expect("內建的預設值讀不進來：這是程式本身壞了"),
            Some(error),
        ),
    };
    let console_log = folder
        .clone()
        .unwrap_or_else(std::env::temp_dir)
        .join(CONSOLE_LOG);
    let tick = Duration::from_millis(settings.tick_ms);
    let autostart_default = settings.autostart_default;
    let exe_name = settings.agent_exe.clone();
    let local_app_data = std::env::var_os("LOCALAPPDATA").map(PathBuf::from);
    let default_product = Product::from_label(&settings.product_default).unwrap_or(Product::Micro);
    let choice_file = folder.as_ref().map(|dir| dir.join(PRODUCT_FILE));
    let choice = match choice_file.as_ref().filter(|file| file.exists()) {
        None => Ok(default_product), // 還沒選過
        Some(file) => std::fs::read_to_string(file)
            .map_err(|e| format!("讀不到記住的交易商品 {}（{e}）", file.display()))
            .and_then(|text| read_choice(Some(&text), default_product)),
    };
    let mut shell = Shell::new(
        settings,
        settings_error,
        local_app_data,
        console_log.clone(),
        &app.package_info().version.to_string(),
        choice,
    );
    if let Some(problem) = first_run(app, folder.as_ref(), autostart_default) {
        shell.note(Kind::Warn, &problem, unix_now());
    }
    let host = WinHost::new(shell.located().exe.clone(), exe_name, console_log);
    let shared: Shared = Arc::new(Mutex::new(Inner {
        shell,
        host,
        probe: NetProbe,
        snapshot: None,
        quitting: false,
        told_hidden: false,
    }));
    app.manage(shared.clone());
    build_tray(app)?;
    if !autostarted {
        show_main(app);
    }
    let handle = app.clone();
    std::thread::spawn(move || background(handle, shared, tick));
    Ok(())
}

/// 把桌面程式跑起來。`autostarted`＝這一次是開機自動啟動帶起來的。
pub fn run(autostarted: bool) {
    tauri::Builder::default()
        // 同時只能開一份：再開一次只是把原來那一份的視窗叫出來
        .plugin(tauri_plugin_single_instance::init(|app, _args, _cwd| show_main(app)))
        .plugin(tauri_plugin_notification::init())
        .plugin(tauri_plugin_autostart::init(
            MacosLauncher::LaunchAgent,
            Some(vec![AUTOSTART_FLAG]),
        ))
        .setup(move |app| {
            setup(app.handle(), autostarted)?;
            Ok(())
        })
        .on_window_event(|window, event| {
            if let WindowEvent::CloseRequested { api, .. } = event {
                // 按叉叉＝收到右下角，交易程式繼續跑
                api.prevent_close();
                let _ = window.hide();
                let app = window.app_handle();
                let shared = app.state::<Shared>();
                let first = !std::mem::replace(&mut lock(&shared).told_hidden, true);
                if first {
                    let toast = Toast {
                        key: "hidden".to_string(),
                        title: format!("{APP_NAME}還在跑"),
                        body: "視窗收到右下角了，交易程式繼續跑。要整個結束：右下角圖示按右鍵 →「結束」。".to_string(),
                    };
                    // 這一則只是提醒，發不出去不影響任何事
                    let _ = notify(app, &toast);
                }
            }
        })
        .invoke_handler(tauri::generate_handler![
            get_snapshot,
            start_agent,
            stop_agent,
            set_product,
            set_loss_limit,
            set_live_trading,
            set_autostart,
            open_place,
            quit_app
        ])
        .run(tauri::generate_context!())
        .expect("桌面程式起不來");
}
