//! 從程序清單裡找「已經在跑的交易程式」（AC5 的第一種找法）。
//!
//! 安裝好的 agent 自己是 `twquant-agent.exe launch`，它開出來的五支程序也叫 `twquant-agent.exe`，
//! 所以最上面那一支＝名字對、而且不是另一個同名程序開出來的。

/// 程序清單裡的一筆：編號、誰開的、執行檔的名字。
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ProcInfo {
    pub pid: u32,
    pub parent: u32,
    pub name: String,
}

fn same_name(proc_name: &str, exe_name: &str) -> bool {
    proc_name.eq_ignore_ascii_case(exe_name)
}

/// 清單裡每一個最上層的交易程式（通常只有一個；有兩個以上就是出事了）。照編號排。
pub fn agent_roots(procs: &[ProcInfo], exe_name: &str) -> Vec<u32> {
    let agents: Vec<&ProcInfo> = procs
        .iter()
        .filter(|p| same_name(&p.name, exe_name))
        .collect();
    let mut roots: Vec<u32> = agents
        .iter()
        .filter(|p| {
            !agents
                .iter()
                .any(|other| other.pid == p.parent && other.pid != p.pid)
        })
        .map(|p| p.pid)
        .collect();
    roots.sort_unstable();
    roots
}

/// 這個編號還在不在、而且還是那支程式（編號會被 Windows 拿去給別的程序用）。
pub fn still_agent(procs: &[ProcInfo], pid: u32, exe_name: &str) -> bool {
    procs
        .iter()
        .any(|p| p.pid == pid && same_name(&p.name, exe_name))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn p(pid: u32, parent: u32, name: &str) -> ProcInfo {
        ProcInfo {
            pid,
            parent,
            name: name.to_string(),
        }
    }

    const EXE: &str = "twquant-agent.exe";

    #[test]
    fn test_ac5_top_agent_is_the_one_not_started_by_another_agent() {
        // 2026-12-03 這台電腦上真的那一棵：23560 是 launch，其餘五支是它開的
        let procs = vec![
            p(9920, 4, "explorer.exe"),
            p(23560, 9920, EXE),
            p(8044, 23560, EXE),
            p(23568, 23560, EXE),
            p(34568, 23560, EXE),
            p(29716, 23560, EXE),
            p(3252, 23560, EXE),
            p(26396, 24320, "python.exe"),
        ];
        assert_eq!(agent_roots(&procs, EXE), vec![23560]);
    }

    #[test]
    fn test_ac5_no_agent_running_gives_nothing() {
        let procs = vec![p(1, 0, "explorer.exe"), p(2, 1, "python.exe")];
        assert!(agent_roots(&procs, EXE).is_empty());
        assert!(agent_roots(&[], EXE).is_empty());
    }

    #[test]
    fn test_ac5_two_separate_agents_are_both_reported() {
        let procs = vec![
            p(10, 1, EXE),
            p(11, 10, EXE),
            p(20, 1, "TWQUANT-AGENT.EXE"),
            p(21, 20, EXE),
        ];
        assert_eq!(agent_roots(&procs, EXE), vec![10, 20]);
    }

    #[test]
    fn test_ac5_agent_whose_parent_already_exited_still_counts_as_top() {
        // 開它的那個視窗關掉了：parent 指到一個已經不在清單裡的編號
        let procs = vec![p(50, 49, EXE), p(51, 50, EXE)];
        assert_eq!(agent_roots(&procs, EXE), vec![50]);
    }

    #[test]
    fn test_ac5_a_reused_pid_is_not_mistaken_for_the_agent() {
        let procs = vec![p(50, 1, "notepad.exe"), p(60, 1, EXE)];
        assert!(!still_agent(&procs, 50, EXE));
        assert!(still_agent(&procs, 60, EXE));
        assert!(!still_agent(&procs, 70, EXE));
    }
}
