# twquant 交易程式（桌面程式）

一個 Windows 視窗程式，顧著 Python 寫的交易 agent（`twquant-agent.exe`）：
把它開起來、它死了就重開、顯示今天的狀態與紀錄、有警告就跳 Windows 通知、開機自己啟動。
規格是 [`autotrade/SPEC.md`](../SPEC.md) 的 A-025，為什麼這樣做在 [`DECISIONS.md`](../../DECISIONS.md) 的 D-232。

**這個程式不下單。** 開始自動交易、暫停、平倉、緊急停止都在交易網站上；這裡連送指令的程式碼都沒有
（`core/tests/guard.rs` 會擋）。它也不連資料庫、不讀放金鑰的檔。

## 怎麼拿到安裝檔

這台電腦沒有裝 Rust 也沒關係：GitHub 會幫忙編。

1. 到 repo 的 Actions → `autotrade-desktop` → 最新一次綠色的執行。
2. 頁面最下面下載 `twquant-desktop-installer`，解開是一個 `…-setup.exe`。
3. 執行它（不用系統管理員）。裝好之後開始功能表有「twquant 交易程式」。

前提：交易 agent 本身要先裝好（`autotrade/packaging/` 的安裝檔，裝在
`%LOCALAPPDATA%\Programs\twquant-agent`，旁邊有填好的 `launch.toml`）。沒裝的話這個程式會直接說缺什麼。

## 資料夾

| 路徑 | 內容 |
|---|---|
| `core/` | 純邏輯（Rust），不依賴視窗；**測試都在這裡**（`cargo test -p shell-core`） |
| `src-tauri/` | 視窗、右下角圖示、通知、開機啟動、真的去開關程序的那一半（Tauri v2） |
| `ui/` | 畫面：三個靜態檔，沒有打包工具、不載入外面的東西 |
| `defaults.toml` | 所有門檻與預設值；使用者要改，寫在 `%APPDATA%\twquant-desktop\settings.toml`（只寫要改的那幾項） |
| `preview/` | 在瀏覽器裡用假資料看畫面，不會被打包 |
| `tools/make_icons.py` | 重畫圖示 |

## 開發

```powershell
# 只看畫面（不用 Rust）：http://127.0.0.1:4317 ，網址加 ?case=off / halted / blocked / empty 看其他情況
node preview/serve.cjs

# 閘門（要 Rust 與 MSVC Build Tools）
cargo fmt --all -- --check
cargo clippy --workspace --all-targets --locked -- -D warnings
cargo test -p shell-core --locked

# 跑起來 / 打包成安裝檔（產物在 target\release\bundle\nsis\）
npm ci
npx tauri dev
npx tauri build
```

裝 Rust 的指令（使用者自己執行）：

```powershell
winget install Rustlang.Rustup
```

```powershell
winget install Microsoft.VisualStudio.2022.BuildTools --override "--wait --passive --add Microsoft.VisualStudio.Workload.VCTools --includeRecommended"
```

## 這個程式自己寫的檔

都在 `%APPDATA%\twquant-desktop\`：`settings.toml`（使用者自己建才有）、`agent-console.log`（交易程式印的東西，
開不起來時看這裡）、`first-run-done`（第一次執行的記號）。它自己做了什麼（開、關、重開）只顯示在畫面的紀錄裡
（來源標「本程式」），不寫進 agent 的 `agent.log`——那個檔只有 agent 寫。
