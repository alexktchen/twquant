//! twquant 交易程式（桌面程式，SPEC A-025）的進入點。
//!
//! 同一個 exe 有兩種跑法：平常是桌面程式；帶 `--interrupt <程序編號>` 時是一個馬上結束的小幫手，
//! 只負責對那支程序送出「Ctrl+C」（見 `winproc`）。

#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

mod app;
mod winproc;

fn main() {
    let args: Vec<String> = std::env::args().collect();
    if let Some(code) = winproc::helper_from_args(&args) {
        std::process::exit(code);
    }
    app::run(args.iter().any(|arg| arg == app::AUTOSTART_FLAG));
}
