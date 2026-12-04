//! twquant 交易程式（桌面程式，SPEC A-025／D-232）的純邏輯。
//!
//! 這個 crate 不開視窗、不開程序、不連網路：真的去開／關程序的那一半在 `src-tauri`，
//! 透過 [`supervise::Host`] 與 [`shell::Probe`] 兩個介面接進來，所以這裡全部可以用假的來測。
//!
//! 它不下單、不武裝、不連資料庫、不讀放金鑰的那個檔（AC13，`tests/guard.rs` 守著）。

pub mod account;
pub mod alerts;
pub mod clock;
pub mod detect;
pub mod icon;
pub mod live_switch;
pub mod logtail;
pub mod loss_limit;
pub mod names;
pub mod preflight;
pub mod product;
pub mod settings;
pub mod shell;
pub mod status;
pub mod supervise;
pub mod view;
