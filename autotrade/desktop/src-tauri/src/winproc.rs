//! 真的去碰 Windows 程序的那一半：開交易程式、看它還在不在、請它結束、強制結束、看埠通不通。
//!
//! 判斷都在 `shell-core`（有測試）；這裡只有呼叫 Windows。這個檔沒有自動測試——它做的事要真的程序才驗得了，
//! 做法在 2026-12-03 用 Python 的測試程序在這台電腦上驗過（SPEC A-025 的完成紀錄）。

use std::fs::{self, File, OpenOptions};
use std::net::{TcpStream, ToSocketAddrs};
use std::os::windows::process::CommandExt;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::time::Duration;

use shell_core::detect::{agent_roots, still_agent, ProcInfo};
use shell_core::names::{LAUNCH_COMMAND, LAUNCH_FILE_FLAG};
use shell_core::shell::Probe;
use shell_core::supervise::{Alive, Host};
use windows_sys::Win32::Foundation::{CloseHandle, INVALID_HANDLE_VALUE};
use windows_sys::Win32::System::Console::{
    AttachConsole, FreeConsole, GenerateConsoleCtrlEvent, SetConsoleCtrlHandler, CTRL_C_EVENT,
};
use windows_sys::Win32::System::Diagnostics::ToolHelp::{
    CreateToolhelp32Snapshot, Process32FirstW, Process32NextW, PROCESSENTRY32W, TH32CS_SNAPPROCESS,
};

/// 帶這個參數時，這個 exe 是送中斷的小幫手，不是桌面程式。
pub const INTERRUPT_FLAG: &str = "--interrupt";
/// Windows 的 CREATE_NO_WINDOW：開出來的程序有主控台（收得到 Ctrl+C）但沒有黑色視窗。
const CREATE_NO_WINDOW: u32 = 0x0800_0000;
/// 送出中斷之後多留這麼久才離開主控台，讓 Windows 把訊號送完（這是機制，不是可以調的門檻）。
const INTERRUPT_SETTLE: Duration = Duration::from_millis(500);
/// 交易程式印的東西存檔超過這麼大，下次開它之前先清掉（只是為了不讓檔案無限長大）。
const CONSOLE_LOG_MAX_BYTES: u64 = 1_048_576;

/// 現在所有程序的清單（編號、誰開的、執行檔名）。
pub fn list_processes() -> Result<Vec<ProcInfo>, String> {
    // SAFETY: 照 Windows 文件的用法：拿快照、給足夠大的結構並填好 dwSize、用完關掉。
    unsafe {
        let snapshot = CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0);
        if snapshot == INVALID_HANDLE_VALUE {
            return Err(format!(
                "拿不到程序清單：{}",
                std::io::Error::last_os_error()
            ));
        }
        let mut entry: PROCESSENTRY32W = std::mem::zeroed();
        entry.dwSize = std::mem::size_of::<PROCESSENTRY32W>() as u32;
        let mut out = Vec::new();
        let mut more = Process32FirstW(snapshot, &mut entry);
        while more != 0 {
            let name_len = entry
                .szExeFile
                .iter()
                .position(|unit| *unit == 0)
                .unwrap_or(entry.szExeFile.len());
            out.push(ProcInfo {
                pid: entry.th32ProcessID,
                parent: entry.th32ParentProcessID,
                name: String::from_utf16_lossy(&entry.szExeFile[..name_len]),
            });
            more = Process32NextW(snapshot, &mut entry);
        }
        CloseHandle(snapshot);
        Ok(out)
    }
}

/// 小幫手：`<exe> --interrupt <程序編號>`。不是這種跑法就回 None。
pub fn helper_from_args(args: &[String]) -> Option<i32> {
    let at = args.iter().position(|arg| arg == INTERRUPT_FLAG)?;
    let pid = args.get(at + 1).and_then(|text| text.parse::<u32>().ok());
    Some(match pid {
        Some(pid) => send_interrupt(pid),
        None => 2,
    })
}

/// 對那支程序所在的主控台送 Ctrl+C：同一個主控台上的每一支程序（agent 與它開的五支）都會收到，各自收尾。
/// 跟使用者在 agent 的視窗按 Ctrl+C 一模一樣。回傳結束碼：0＝送出去了。
fn send_interrupt(pid: u32) -> i32 {
    // SAFETY: 四個都是單純的 Windows 呼叫，沒有指標。先離開自己的主控台、接上對方的、
    // 讓自己忽略 Ctrl+C（不然自己也會被中斷）、送出、再離開。這支小幫手做完就結束，不影響桌面程式本身。
    unsafe {
        FreeConsole();
        if AttachConsole(pid) == 0 {
            return 3;
        }
        SetConsoleCtrlHandler(None, 1);
        let sent = GenerateConsoleCtrlEvent(CTRL_C_EVENT, 0);
        std::thread::sleep(INTERRUPT_SETTLE);
        FreeConsole();
        if sent == 0 {
            4
        } else {
            0
        }
    }
}

/// 交易程式這支程序：開、看、關。
pub struct WinHost {
    /// 交易程式的 exe（每一輪由外面更新成最新找到的位置）
    pub exe: PathBuf,
    /// 交易程式印的東西存在哪
    pub console_log: PathBuf,
    /// exe 的檔名：從程序清單認它用
    pub exe_name: String,
    child: Option<Child>,
}

impl WinHost {
    pub fn new(exe: PathBuf, exe_name: String, console_log: PathBuf) -> WinHost {
        WinHost {
            exe,
            console_log,
            exe_name,
            child: None,
        }
    }

    fn own_pid(&self) -> Option<u32> {
        self.child.as_ref().map(Child::id)
    }

    fn open_console_log(&self) -> Result<File, String> {
        let problem = |e: std::io::Error| format!("開不了 {}：{e}", self.console_log.display());
        if let Some(parent) = self.console_log.parent() {
            fs::create_dir_all(parent).map_err(problem)?;
        }
        let too_big =
            fs::metadata(&self.console_log).is_ok_and(|meta| meta.len() > CONSOLE_LOG_MAX_BYTES);
        OpenOptions::new()
            .create(true)
            .append(!too_big)
            .write(true)
            .truncate(too_big)
            .open(&self.console_log)
            .map_err(problem)
    }
}

impl Host for WinHost {
    fn spawn(&mut self, launch_file: Option<&Path>) -> Result<u32, String> {
        let out = self.open_console_log()?;
        let err = out
            .try_clone()
            .map_err(|e| format!("開不了 {}：{e}", self.console_log.display()))?;
        let folder = self
            .exe
            .parent()
            .ok_or_else(|| format!("{} 沒有上一層資料夾", self.exe.display()))?;
        // 「忽略 Ctrl+C」這個旗標會傳給開出來的程序。先清掉，之後要請它結束時它才收得到
        // （2026-12-03 實測：沒清的話，子程序對 Ctrl+C 完全沒反應）。
        // SAFETY: 單純的 Windows 呼叫，沒有指標。
        unsafe {
            SetConsoleCtrlHandler(None, 0);
        }
        let mut command = Command::new(&self.exe);
        command.arg(LAUNCH_COMMAND);
        if let Some(file) = launch_file {
            command.arg(LAUNCH_FILE_FLAG).arg(file);
        }
        let child = command
            .current_dir(folder)
            .stdin(Stdio::null())
            .stdout(Stdio::from(out))
            .stderr(Stdio::from(err))
            .creation_flags(CREATE_NO_WINDOW)
            .spawn()
            .map_err(|e| format!("開不了 {}：{e}", self.exe.display()))?;
        let pid = child.id();
        self.child = Some(child);
        Ok(pid)
    }

    fn alive(&mut self, pid: u32) -> Alive {
        if self.own_pid() == Some(pid) {
            if let Some(child) = self.child.as_mut() {
                return match child.try_wait() {
                    Ok(Some(status)) => {
                        self.child = None;
                        // Windows 的結束碼是沒有正負號的 32 位元；照 agent 紀錄裡的寫法給（例：3221226091）
                        Alive::Exited(status.code().map(|code| i64::from(code as u32)))
                    }
                    // 問不到就先當它還在：寧可晚一點發現它結束，也不要多開一個
                    Ok(None) | Err(_) => Alive::Running,
                };
            }
        }
        match list_processes() {
            Ok(procs) if !still_agent(&procs, pid, &self.exe_name) => Alive::Exited(None),
            // 清單拿不到時一樣先當它還在
            Ok(_) | Err(_) => Alive::Running,
        }
    }

    fn interrupt(&mut self, pid: u32) -> Result<(), String> {
        let me = std::env::current_exe().map_err(|e| format!("不知道自己的 exe 在哪：{e}"))?;
        let status = Command::new(me)
            .arg(INTERRUPT_FLAG)
            .arg(pid.to_string())
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .creation_flags(CREATE_NO_WINDOW)
            .status()
            .map_err(|e| format!("送不出中斷：{e}"))?;
        match status.code() {
            Some(0) => Ok(()),
            Some(3) => {
                Err("接不上交易程式的主控台（它可能已經結束，或不是用主控台開的）".to_string())
            }
            other => Err(format!("送中斷的小幫手回報失敗（{other:?}）")),
        }
    }

    fn kill_tree(&mut self, pid: u32) -> Result<(), String> {
        let status = Command::new("taskkill")
            .args(["/PID", &pid.to_string(), "/T", "/F"])
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .creation_flags(CREATE_NO_WINDOW)
            .status()
            .map_err(|e| format!("叫不動 taskkill：{e}"))?;
        if status.success() {
            Ok(())
        } else {
            Err(format!("taskkill 沒有成功（{:?}）", status.code()))
        }
    }

    fn find_agent(&mut self) -> Result<Option<u32>, String> {
        let procs = list_processes()?;
        let own = self.own_pid();
        Ok(agent_roots(&procs, &self.exe_name)
            .into_iter()
            .find(|pid| Some(*pid) != own))
    }
}

/// 看一個埠通不通：只建立連線就關掉，不送任何東西、不登入。
pub struct NetProbe;

impl Probe for NetProbe {
    fn port_open(&mut self, host: &str, port: u16, timeout_ms: u64) -> bool {
        let Ok(mut addrs) = (host, port).to_socket_addrs() else {
            return false;
        };
        let Some(addr) = addrs.next() else {
            return false;
        };
        TcpStream::connect_timeout(&addr, Duration::from_millis(timeout_ms)).is_ok()
    }
}
