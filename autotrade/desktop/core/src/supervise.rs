//! 顧著交易程式這支程序（AC5～AC7）：開、發現已經有一個就接手、死了重開、關掉。
//!
//! 這裡只有判斷，不真的開程序：真的那一半（Windows）實作 [`Host`]，測試用假的。
//! 「開始／停止自動交易」不在這裡——那是交易程式裡待命／運作的切換，只能從網站按。

use std::path::{Path, PathBuf};

/// 重開與關掉要用的秒數（從設定來）。
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Timing {
    pub restart_wait_s: i64,
    pub restart_wait_max_s: i64,
    pub steady_s: i64,
    pub stop_grace_s: i64,
    pub activity_fresh_s: i64,
}

/// 一支程序還在不在。
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Alive {
    Running,
    /// 結束了；結束碼不知道的時候是 None（不是我們開的那種）
    Exited(Option<i64>),
}

/// 真的去碰程序的那一半。
pub trait Host {
    /// 把交易程式開起來，回傳它的編號。`launch_file`＝要它照哪一份啟動設定檔開（None＝它自己旁邊的 launch.toml）。
    fn spawn(&mut self, launch_file: Option<&Path>) -> Result<u32, String>;
    /// 這個編號的交易程式還在不在。
    fn alive(&mut self, pid: u32) -> Alive;
    /// 請它自己收尾（等於在它的視窗按 Ctrl+C）。
    fn interrupt(&mut self, pid: u32) -> Result<(), String>;
    /// 強制結束它和它開出來的所有程序。
    fn kill_tree(&mut self, pid: u32) -> Result<(), String>;
    /// 找一個不是我們開的、已經在跑的交易程式。清單拿不到要回錯誤（不能當成沒有）。
    fn find_agent(&mut self) -> Result<Option<u32>, String>;
}

/// 這一輪從外面看到的事實。
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Seen {
    /// 可以開嗎；不行的話是原因（找不到 exe、找不到 launch.toml…）
    pub ready: Result<(), String>,
    /// 今天的資料夾裡有沒有剛更新過的心跳檔／指令檔（有人在跑的跡象）
    pub activity_fresh: bool,
    /// 要交易程式照哪一份啟動設定檔開（選了小台時是產生的那一份；None＝它自己旁邊的 launch.toml）
    pub launch_file: Option<PathBuf>,
}

/// 現在在哪一步。
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Phase {
    /// 沒在跑，也沒有要開
    Off,
    /// 想開但開不了
    Blocked { reason: String },
    /// 剛結束或剛開失敗，等到 `until` 再開
    Waiting { until: i64 },
    /// 在跑。`pid` 是 None＝只從心跳檔知道有人在跑，不知道是哪一支。`ours`＝是不是這個程式開的
    Running {
        pid: Option<u32>,
        since: i64,
        ours: bool,
    },
    /// 已經請它結束，在等
    Stopping { pid: u32, since: i64, forced: bool },
}

/// 這一輪發生了什麼（給紀錄與通知用）。
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Event {
    Started {
        pid: u32,
    },
    Adopted {
        pid: Option<u32>,
    },
    Died {
        code: Option<i64>,
        lived_s: i64,
        retry_in_s: i64,
        ours: bool,
    },
    SpawnFailed {
        error: String,
        retry_in_s: i64,
    },
    Blocked {
        reason: String,
    },
    StopAsked {
        pid: u32,
    },
    StopForced {
        pid: u32,
    },
    StopProblem {
        error: String,
    },
    Stopped {
        forced: bool,
    },
    /// 只從心跳檔知道的那一種，沒辦法從這裡關
    CannotStop,
}

/// 顧著交易程式的那個狀態機。`tick` 用時鐘定時叫。
#[derive(Debug)]
pub struct Supervisor {
    timing: Timing,
    want: bool,
    phase: Phase,
    wait_s: i64,
    quiet_until: i64,
}

impl Supervisor {
    /// `want`＝一開始要不要把交易程式開起來。
    pub fn new(timing: Timing, want: bool) -> Supervisor {
        Supervisor {
            timing,
            want,
            phase: Phase::Off,
            wait_s: timing.restart_wait_s,
            quiet_until: i64::MIN,
        }
    }

    pub fn phase(&self) -> &Phase {
        &self.phase
    }

    /// 使用者要不要它跑著。
    pub fn wanted(&self) -> bool {
        self.want
    }

    /// 在跑（含正在關的那幾秒）。
    pub fn running(&self) -> bool {
        matches!(self.phase, Phase::Running { .. } | Phase::Stopping { .. })
    }

    fn next_wait(&mut self) -> i64 {
        let wait = self.wait_s;
        self.wait_s = (self.wait_s * 2).min(self.timing.restart_wait_max_s);
        wait
    }

    fn block(&mut self, reason: String, out: &mut Vec<Event>) {
        let same = matches!(&self.phase, Phase::Blocked { reason: old } if *old == reason);
        if !same {
            out.push(Event::Blocked {
                reason: reason.clone(),
            });
        }
        self.phase = Phase::Blocked { reason };
    }

    fn try_start(&mut self, host: &mut dyn Host, seen: &Seen, now: i64, out: &mut Vec<Event>) {
        // 先確定沒有別人已經在跑：開第二個會兩邊一起接指令
        let found = match host.find_agent() {
            Ok(found) => found,
            Err(error) => {
                self.block(
                    format!("沒辦法確認有沒有已經在跑的交易程式，先不開：{error}"),
                    out,
                );
                return;
            }
        };
        if let Some(pid) = found {
            self.phase = Phase::Running {
                pid: Some(pid),
                since: now,
                ours: false,
            };
            out.push(Event::Adopted { pid: Some(pid) });
            return;
        }
        // 我們自己開的那一個剛結束時，它留下的心跳檔還是新的：那幾秒不拿它當「有人在跑」
        if seen.activity_fresh && now >= self.quiet_until {
            self.phase = Phase::Running {
                pid: None,
                since: now,
                ours: false,
            };
            out.push(Event::Adopted { pid: None });
            return;
        }
        if let Err(reason) = &seen.ready {
            self.block(reason.clone(), out);
            return;
        }
        match host.spawn(seen.launch_file.as_deref()) {
            Ok(pid) => {
                self.phase = Phase::Running {
                    pid: Some(pid),
                    since: now,
                    ours: true,
                };
                out.push(Event::Started { pid });
            }
            Err(error) => {
                let wait = self.next_wait();
                self.phase = Phase::Waiting { until: now + wait };
                out.push(Event::SpawnFailed {
                    error,
                    retry_in_s: wait,
                });
            }
        }
    }

    fn on_exit(
        &mut self,
        code: Option<i64>,
        since: i64,
        ours: bool,
        now: i64,
        out: &mut Vec<Event>,
    ) {
        self.quiet_until = now + self.timing.activity_fresh_s;
        let lived_s = now - since;
        if lived_s >= self.timing.steady_s {
            self.wait_s = self.timing.restart_wait_s; // 活得夠久：不是一開就死，間隔從頭算
        }
        if !self.want {
            self.phase = Phase::Off;
            out.push(Event::Stopped { forced: false });
            return;
        }
        let wait = self.next_wait();
        self.phase = Phase::Waiting { until: now + wait };
        out.push(Event::Died {
            code,
            lived_s,
            retry_in_s: wait,
            ours,
        });
    }

    /// 看一輪。回傳這一輪發生的事。
    pub fn tick(&mut self, host: &mut dyn Host, seen: &Seen, now: i64) -> Vec<Event> {
        let mut out = Vec::new();
        match self.phase.clone() {
            Phase::Off | Phase::Blocked { .. } => {
                if self.want {
                    self.try_start(host, seen, now, &mut out);
                } else {
                    self.phase = Phase::Off;
                }
            }
            Phase::Waiting { until } => {
                if !self.want {
                    self.phase = Phase::Off;
                } else if now >= until {
                    self.try_start(host, seen, now, &mut out);
                }
            }
            Phase::Running {
                pid: Some(pid),
                since,
                ours,
            } => {
                if let Alive::Exited(code) = host.alive(pid) {
                    self.on_exit(code, since, ours, now, &mut out);
                }
            }
            Phase::Running {
                pid: None,
                since,
                ours,
            } => {
                // 只從心跳檔知道的那一種：看得到是哪一支了就記下來；跡象沒了就當它結束
                match host.find_agent() {
                    Ok(Some(pid)) => {
                        self.phase = Phase::Running {
                            pid: Some(pid),
                            since,
                            ours,
                        };
                    }
                    _ if !seen.activity_fresh => self.on_exit(None, since, ours, now, &mut out),
                    _ => {}
                }
            }
            Phase::Stopping { pid, since, forced } => match host.alive(pid) {
                Alive::Exited(_) => {
                    self.quiet_until = now + self.timing.activity_fresh_s;
                    self.phase = Phase::Off;
                    out.push(Event::Stopped { forced });
                }
                Alive::Running => {
                    if !forced && now - since >= self.timing.stop_grace_s {
                        match host.kill_tree(pid) {
                            Ok(()) => out.push(Event::StopForced { pid }),
                            Err(error) => out.push(Event::StopProblem { error }),
                        }
                        self.phase = Phase::Stopping {
                            pid,
                            since,
                            forced: true,
                        };
                    }
                }
            },
        }
        out
    }

    /// 使用者按「打開」：下一輪就開（原本在等重開的話不用再等）。
    pub fn request_start(&mut self) {
        self.want = true;
        self.wait_s = self.timing.restart_wait_s;
        if matches!(self.phase, Phase::Waiting { .. }) {
            self.phase = Phase::Off;
        }
    }

    /// 換了交易商品：請它自己收尾，收完再照新的設定開（AC15）。只從心跳檔知道的那一種關不了，下次開才會換。
    pub fn request_restart(&mut self, host: &mut dyn Host, now: i64) -> Vec<Event> {
        let out = self.request_stop(host, now);
        self.want = true;
        self.wait_s = self.timing.restart_wait_s;
        out
    }

    /// 使用者按「關掉」：請它自己收尾，之後不重開。
    pub fn request_stop(&mut self, host: &mut dyn Host, now: i64) -> Vec<Event> {
        self.want = false;
        match self.phase.clone() {
            Phase::Running { pid: Some(pid), .. } => {
                let mut out = vec![Event::StopAsked { pid }];
                if let Err(error) = host.interrupt(pid) {
                    // 請不動：照樣等，到時間就強制結束
                    out.push(Event::StopProblem { error });
                }
                self.phase = Phase::Stopping {
                    pid,
                    since: now,
                    forced: false,
                };
                out
            }
            Phase::Running { pid: None, .. } => vec![Event::CannotStop],
            Phase::Stopping { .. } => Vec::new(),
            Phase::Off | Phase::Blocked { .. } | Phase::Waiting { .. } => {
                self.phase = Phase::Off;
                Vec::new()
            }
        }
    }
}

#[cfg(test)]
pub(crate) mod tests {
    use super::*;

    /// 假的程序世界：記下被叫了什麼，回答照測試設定的。
    #[derive(Default)]
    pub(crate) struct FakeHost {
        pub next_pid: u32,
        pub spawned: Vec<u32>,
        pub spawn_error: Option<String>,
        pub exited: Vec<(u32, Option<i64>)>,
        pub external: Option<u32>,
        pub list_error: Option<String>,
        pub interrupted: Vec<u32>,
        pub interrupt_error: Option<String>,
        pub killed: Vec<u32>,
        pub launch_files: Vec<Option<PathBuf>>,
    }

    impl Host for FakeHost {
        fn spawn(&mut self, launch_file: Option<&Path>) -> Result<u32, String> {
            self.launch_files.push(launch_file.map(Path::to_path_buf));
            if let Some(error) = &self.spawn_error {
                return Err(error.clone());
            }
            self.next_pid += 100;
            self.spawned.push(self.next_pid);
            Ok(self.next_pid)
        }
        fn alive(&mut self, pid: u32) -> Alive {
            match self.exited.iter().find(|(p, _)| *p == pid) {
                Some((_, code)) => Alive::Exited(*code),
                None => Alive::Running,
            }
        }
        fn interrupt(&mut self, pid: u32) -> Result<(), String> {
            self.interrupted.push(pid);
            match &self.interrupt_error {
                Some(error) => Err(error.clone()),
                None => Ok(()),
            }
        }
        fn kill_tree(&mut self, pid: u32) -> Result<(), String> {
            self.killed.push(pid);
            Ok(())
        }
        fn find_agent(&mut self) -> Result<Option<u32>, String> {
            match &self.list_error {
                Some(error) => Err(error.clone()),
                None => Ok(self.external),
            }
        }
    }

    pub(crate) const TIMING: Timing = Timing {
        restart_wait_s: 2,
        restart_wait_max_s: 60,
        steady_s: 120,
        stop_grace_s: 15,
        activity_fresh_s: 30,
    };

    fn ok() -> Seen {
        Seen {
            ready: Ok(()),
            activity_fresh: false,
            launch_file: None,
        }
    }

    fn started() -> (Supervisor, FakeHost) {
        let (mut sup, mut host) = (Supervisor::new(TIMING, true), FakeHost::default());
        assert_eq!(
            sup.tick(&mut host, &ok(), 1000),
            vec![Event::Started { pid: 100 }]
        );
        (sup, host)
    }

    #[test]
    fn test_ac6_first_tick_starts_the_agent_once() {
        let (mut sup, mut host) = started();
        assert_eq!(
            sup.phase(),
            &Phase::Running {
                pid: Some(100),
                since: 1000,
                ours: true
            }
        );
        for now in 1001..1010 {
            assert!(sup.tick(&mut host, &ok(), now).is_empty());
        }
        assert_eq!(host.spawned, vec![100]);
    }

    #[test]
    fn test_ac5_an_agent_already_running_is_adopted_not_doubled() {
        let (mut sup, mut host) = (Supervisor::new(TIMING, true), FakeHost::default());
        host.external = Some(23560);
        assert_eq!(
            sup.tick(&mut host, &ok(), 1000),
            vec![Event::Adopted { pid: Some(23560) }]
        );
        assert_eq!(
            sup.phase(),
            &Phase::Running {
                pid: Some(23560),
                since: 1000,
                ours: false
            }
        );
        assert!(host.spawned.is_empty());
    }

    #[test]
    fn test_ac5_fresh_heartbeat_alone_also_counts_as_already_running() {
        let (mut sup, mut host) = (Supervisor::new(TIMING, true), FakeHost::default());
        let fresh = Seen {
            ready: Ok(()),
            activity_fresh: true,
            launch_file: None,
        };
        assert_eq!(
            sup.tick(&mut host, &fresh, 1000),
            vec![Event::Adopted { pid: None }]
        );
        assert!(sup.tick(&mut host, &fresh, 1001).is_empty());
        assert!(host.spawned.is_empty());
        // 後來在清單裡看得到是哪一支了：記下編號，之後就看得住它
        host.external = Some(77);
        sup.tick(&mut host, &fresh, 1002);
        assert_eq!(
            sup.phase(),
            &Phase::Running {
                pid: Some(77),
                since: 1000,
                ours: false
            }
        );
    }

    #[test]
    fn test_ac5_when_the_adopted_one_goes_away_we_start_our_own() {
        let (mut sup, mut host) = (Supervisor::new(TIMING, true), FakeHost::default());
        let fresh = Seen {
            ready: Ok(()),
            activity_fresh: true,
            launch_file: None,
        };
        sup.tick(&mut host, &fresh, 1000);
        let events = sup.tick(&mut host, &ok(), 1040);
        assert_eq!(
            events,
            vec![Event::Died {
                code: None,
                lived_s: 40,
                retry_in_s: 2,
                ours: false
            }]
        );
        assert!(sup.tick(&mut host, &ok(), 1041).is_empty());
        assert_eq!(
            sup.tick(&mut host, &ok(), 1042),
            vec![Event::Started { pid: 100 }]
        );
    }

    #[test]
    fn test_ac5_if_the_process_list_cannot_be_read_nothing_is_started() {
        let (mut sup, mut host) = (Supervisor::new(TIMING, true), FakeHost::default());
        host.list_error = Some("拒絕存取".into());
        let events = sup.tick(&mut host, &ok(), 1000);
        assert!(matches!(&events[..], [Event::Blocked { reason }] if reason.contains("拒絕存取")));
        // 同一個原因不重複講
        assert!(sup.tick(&mut host, &ok(), 1001).is_empty());
        assert!(host.spawned.is_empty());
        host.list_error = None;
        assert_eq!(
            sup.tick(&mut host, &ok(), 1002),
            vec![Event::Started { pid: 100 }]
        );
    }

    #[test]
    fn test_ac6_a_dead_agent_is_restarted_with_doubling_waits() {
        let (mut sup, mut host) = started();
        let mut now = 1000;
        let mut waits = Vec::new();
        for round in 0..7u32 {
            let pid = 100 * (round + 1);
            now += 1; // 每次只活 1 秒
            host.exited.push((pid, Some(3)));
            let events = sup.tick(&mut host, &ok(), now);
            let wait = match &events[..] {
                [Event::Died {
                    code: Some(3),
                    lived_s: 1,
                    retry_in_s,
                    ours: true,
                }] => *retry_in_s,
                other => panic!("第 {round} 次：{other:?}"),
            };
            waits.push(wait);
            // 還沒到時間不開
            assert!(sup.tick(&mut host, &ok(), now + wait - 1).is_empty());
            now += wait;
            assert_eq!(
                sup.tick(&mut host, &ok(), now),
                vec![Event::Started { pid: pid + 100 }]
            );
        }
        assert_eq!(waits, vec![2, 4, 8, 16, 32, 60, 60]);
    }

    #[test]
    fn test_ac6_living_long_enough_resets_the_wait() {
        let (mut sup, mut host) = started();
        host.exited.push((100, Some(1)));
        sup.tick(&mut host, &ok(), 1001); // 等 2 秒
        sup.tick(&mut host, &ok(), 1003); // 開第二個（pid 200），下次要等 4 秒
        host.exited.push((200, Some(1)));
        let events = sup.tick(&mut host, &ok(), 1003 + 120);
        assert!(
            matches!(
                &events[..],
                [Event::Died {
                    lived_s: 120,
                    retry_in_s: 2,
                    ..
                }]
            ),
            "{events:?}"
        );
    }

    #[test]
    fn test_ac6_missing_exe_blocks_and_recovers_when_fixed() {
        let (mut sup, mut host) = (Supervisor::new(TIMING, true), FakeHost::default());
        let missing = Seen {
            ready: Err("找不到交易程式".into()),
            activity_fresh: false,
            launch_file: None,
        };
        assert_eq!(
            sup.tick(&mut host, &missing, 1000),
            vec![Event::Blocked {
                reason: "找不到交易程式".into()
            }]
        );
        assert!(sup.tick(&mut host, &missing, 1001).is_empty());
        assert!(host.spawned.is_empty());
        assert_eq!(
            sup.tick(&mut host, &ok(), 1002),
            vec![Event::Started { pid: 100 }]
        );
    }

    #[test]
    fn test_ac6_spawn_failure_is_reported_and_retried() {
        let (mut sup, mut host) = (Supervisor::new(TIMING, true), FakeHost::default());
        host.spawn_error = Some("拒絕存取".into());
        assert_eq!(
            sup.tick(&mut host, &ok(), 1000),
            vec![Event::SpawnFailed {
                error: "拒絕存取".into(),
                retry_in_s: 2
            }]
        );
        assert!(sup.tick(&mut host, &ok(), 1001).is_empty());
        host.spawn_error = None;
        assert_eq!(
            sup.tick(&mut host, &ok(), 1002),
            vec![Event::Started { pid: 100 }]
        );
    }

    #[test]
    fn test_ac6_own_leftover_heartbeat_is_not_mistaken_for_another_agent() {
        let (mut sup, mut host) = started();
        host.exited.push((100, Some(1)));
        // 它剛死，心跳檔還是新的
        let fresh = Seen {
            ready: Ok(()),
            activity_fresh: true,
            launch_file: None,
        };
        sup.tick(&mut host, &fresh, 1010);
        assert_eq!(
            sup.tick(&mut host, &fresh, 1012),
            vec![Event::Started { pid: 200 }]
        );
    }

    #[test]
    fn test_ac7_stop_interrupts_first_and_does_not_restart() {
        let (mut sup, mut host) = started();
        assert_eq!(
            sup.request_stop(&mut host, 1100),
            vec![Event::StopAsked { pid: 100 }]
        );
        assert_eq!(host.interrupted, vec![100]);
        assert!(sup.tick(&mut host, &ok(), 1101).is_empty());
        host.exited.push((100, Some(0)));
        assert_eq!(
            sup.tick(&mut host, &ok(), 1103),
            vec![Event::Stopped { forced: false }]
        );
        for now in 1104..1200 {
            assert!(sup.tick(&mut host, &ok(), now).is_empty());
        }
        assert!(host.killed.is_empty());
        assert_eq!(host.spawned, vec![100]);
        assert_eq!(sup.phase(), &Phase::Off);
    }

    #[test]
    fn test_ac7_still_alive_after_the_grace_period_is_force_killed() {
        let (mut sup, mut host) = started();
        sup.request_stop(&mut host, 1100);
        assert!(sup.tick(&mut host, &ok(), 1114).is_empty());
        assert_eq!(
            sup.tick(&mut host, &ok(), 1115),
            vec![Event::StopForced { pid: 100 }]
        );
        // 只強制一次
        assert!(sup.tick(&mut host, &ok(), 1116).is_empty());
        assert_eq!(host.killed, vec![100]);
        host.exited.push((100, None));
        assert_eq!(
            sup.tick(&mut host, &ok(), 1117),
            vec![Event::Stopped { forced: true }]
        );
    }

    #[test]
    fn test_ac7_if_the_interrupt_cannot_be_sent_it_still_ends_by_force() {
        let (mut sup, mut host) = started();
        host.interrupt_error = Some("連不上它的視窗".into());
        let events = sup.request_stop(&mut host, 1100);
        assert_eq!(
            events,
            vec![
                Event::StopAsked { pid: 100 },
                Event::StopProblem {
                    error: "連不上它的視窗".into()
                }
            ]
        );
        assert_eq!(
            sup.tick(&mut host, &ok(), 1115),
            vec![Event::StopForced { pid: 100 }]
        );
    }

    #[test]
    fn test_ac7_start_again_after_stop_spawns_a_new_one() {
        let (mut sup, mut host) = started();
        sup.request_stop(&mut host, 1100);
        host.exited.push((100, Some(0)));
        sup.tick(&mut host, &ok(), 1101);
        sup.request_start();
        assert_eq!(
            sup.tick(&mut host, &ok(), 1102),
            vec![Event::Started { pid: 200 }]
        );
    }

    #[test]
    fn test_ac7_heartbeat_only_agent_cannot_be_stopped_from_here() {
        let (mut sup, mut host) = (Supervisor::new(TIMING, true), FakeHost::default());
        let fresh = Seen {
            ready: Ok(()),
            activity_fresh: true,
            launch_file: None,
        };
        sup.tick(&mut host, &fresh, 1000);
        assert_eq!(sup.request_stop(&mut host, 1001), vec![Event::CannotStop]);
        assert!(host.interrupted.is_empty() && host.killed.is_empty());
        // 之後它自己不見了：因為使用者說過要關，不再開
        let events = sup.tick(&mut host, &ok(), 1050);
        assert_eq!(events, vec![Event::Stopped { forced: false }]);
        assert!(sup.tick(&mut host, &ok(), 1100).is_empty());
        assert!(host.spawned.is_empty());
    }

    #[test]
    fn test_ac7_adopted_agent_can_be_stopped_like_our_own() {
        let (mut sup, mut host) = (Supervisor::new(TIMING, true), FakeHost::default());
        host.external = Some(23560);
        sup.tick(&mut host, &ok(), 1000);
        assert_eq!(
            sup.request_stop(&mut host, 1001),
            vec![Event::StopAsked { pid: 23560 }]
        );
        assert_eq!(host.interrupted, vec![23560]);
    }

    #[test]
    fn test_ac15_restart_asks_it_to_finish_then_starts_with_the_new_launch_file() {
        let (mut sup, mut host) = started();
        assert_eq!(
            sup.request_restart(&mut host, 1100),
            vec![Event::StopAsked { pid: 100 }]
        );
        assert_eq!(host.interrupted, vec![100]);
        let mini = Seen {
            ready: Ok(()),
            activity_fresh: true, // 舊的那支剛留下的心跳檔，不能拿它當「別人在跑」
            launch_file: Some(PathBuf::from("launch.mini.toml")),
        };
        assert!(sup.tick(&mut host, &mini, 1101).is_empty());
        host.exited.push((100, Some(0)));
        assert_eq!(
            sup.tick(&mut host, &mini, 1103),
            vec![Event::Stopped { forced: false }]
        );
        assert_eq!(
            sup.tick(&mut host, &mini, 1104),
            vec![Event::Started { pid: 200 }]
        );
        assert_eq!(
            host.launch_files,
            vec![None, Some(PathBuf::from("launch.mini.toml"))]
        );
        assert!(sup.wanted());
    }

    #[test]
    fn test_ac15_restart_when_nothing_is_running_just_starts() {
        let (mut sup, mut host) = (Supervisor::new(TIMING, false), FakeHost::default());
        assert!(sup.request_restart(&mut host, 1000).is_empty());
        assert_eq!(
            sup.tick(&mut host, &ok(), 1001),
            vec![Event::Started { pid: 100 }]
        );
    }

    #[test]
    fn test_ac6_not_wanted_means_nothing_is_started() {
        let (mut sup, mut host) = (Supervisor::new(TIMING, false), FakeHost::default());
        for now in 1000..1010 {
            assert!(sup.tick(&mut host, &ok(), now).is_empty());
        }
        assert!(host.spawned.is_empty());
        assert!(!sup.running());
    }
}
