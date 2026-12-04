//! 每一輪做的事，全部接在一起：找交易程式、顧著它、讀今天的狀態與紀錄、做開機前檢查、決定要不要跳通知。
//!
//! 真的去碰程序與網路的兩件事（[`Host`]、[`Probe`]）由外面給，所以這裡可以整段用假的測。

use crate::account::read_account;
use crate::live_switch::write_on;
use crate::loss_limit::{read_limit, write_limit};
use std::path::{Path, PathBuf};

use crate::alerts::{event_text, for_event, for_line, CheckWatch, Throttle, Toast};
use crate::clock::taipei;
use crate::logtail::{parse, Book, Kind, Line, Tail};
use crate::names::{AGENT_LOG, HEARTBEAT_NAME, TICKS_NAME};
use crate::preflight::{checks, market, open_hm, Facts};
use crate::product::{prepare_mini, Product};
use crate::settings::Settings;
use crate::supervise::{Event, Host, Phase, Seen, Supervisor, Timing};
use crate::view::{
    activity_age_s, agent_view, file_age_s, heartbeat_lamp, last_lines, locate, overall, read_day,
    DayState, Located, Snapshot,
};

const DAY_S: i64 = 86_400;
/// 畫面上這個程式自己講的話，來源標成這個（畫面會換成「這個程式」）。
pub const OWN_SOURCE: &str = "desktop";

/// 看本機的一個埠通不通（只連線，不登入、不送任何東西）。
pub trait Probe {
    fn port_open(&mut self, host: &str, port: u16, timeout_ms: u64) -> bool;
}

/// 一輪的結果：給畫面的整包東西，和這一輪要跳的通知。
#[derive(Debug)]
pub struct Output {
    pub snapshot: Snapshot,
    pub toasts: Vec<Toast>,
}

/// 桌面程式的全部狀態（不含視窗）。
#[derive(Debug)]
pub struct Shell {
    settings: Settings,
    settings_error: Option<String>,
    local_app_data: Option<PathBuf>,
    console_log: PathBuf,
    version: String,
    supervisor: Supervisor,
    tail: Tail,
    book: Book,
    throttle: Throttle,
    watch: CheckWatch,
    located: Located,
    db_open: Option<bool>,
    next_check_at: i64,
    autostart: Option<bool>,
    good_day: Option<(String, DayState)>,
    bad_reads: u32,
    tail_error: Option<String>,
    product: Product,
    /// 記住的交易商品讀不懂（這時候不開交易程式，等使用者重選）
    choice_error: Option<String>,
    /// 要交易程式照哪一份啟動設定檔開；準備不出來是原因
    launch_for_agent: Result<Option<PathBuf>, String>,
}

impl Shell {
    /// `settings_error`＝使用者的設定檔讀不懂（這時候 `settings` 是預設值）；`console_log`＝交易程式印的東西存在哪；
    /// `choice`＝記住的交易商品（讀不懂的話是原因）。
    pub fn new(
        settings: Settings,
        settings_error: Option<String>,
        local_app_data: Option<PathBuf>,
        console_log: PathBuf,
        version: &str,
        choice: Result<Product, String>,
    ) -> Shell {
        // 預設值在讀設定時檢查過了，這裡一定認得
        let default = Product::from_label(&settings.product_default).unwrap_or(Product::Micro);
        let (product, choice_error) = match choice {
            Ok(product) => (product, None),
            Err(error) => (default, Some(error)),
        };
        let timing = Timing {
            restart_wait_s: settings.restart_wait_s,
            restart_wait_max_s: settings.restart_wait_max_s,
            steady_s: settings.steady_s,
            stop_grace_s: settings.stop_grace_s,
            activity_fresh_s: settings.activity_fresh_s,
        };
        Shell {
            located: locate(&settings, local_app_data.as_deref()),
            supervisor: Supervisor::new(timing, true), // 每次打開桌面程式都把交易程式開起來（D-232 第 6 點）
            tail: Tail::new(),
            book: Book::new(settings.log_keep_lines),
            throttle: Throttle::new(settings.toast_repeat_s),
            watch: CheckWatch::new(),
            db_open: None,
            next_check_at: i64::MIN,
            autostart: None,
            good_day: None,
            bad_reads: 0,
            tail_error: None,
            product,
            choice_error,
            launch_for_agent: Ok(None),
            settings,
            settings_error,
            local_app_data,
            console_log,
            version: version.to_string(),
        }
    }

    pub fn settings(&self) -> &Settings {
        &self.settings
    }

    /// 交易程式裝在哪（外面真的要開程序時用）。
    pub fn located(&self) -> &Located {
        &self.located
    }

    pub fn phase(&self) -> &Phase {
        self.supervisor.phase()
    }

    /// 現在選的交易商品。
    pub fn product(&self) -> Product {
        self.product
    }

    /// 使用者在畫面上換了交易商品（外面已經記到檔案裡了）。交易程式在跑的話請它收尾、照新的重開；
    /// 沒在跑就只是記著，下次開才用。
    pub fn set_product(&mut self, product: Product, host: &mut dyn Host, now: i64) {
        let changed = product != self.product || self.choice_error.is_some();
        self.product = product;
        self.choice_error = None;
        if !changed {
            return;
        }
        self.next_check_at = i64::MIN; // 下一輪先把要用的設定檔準備好
        self.note(
            Kind::Normal,
            &format!("交易商品改成{}。", product.label()),
            now,
        );
        if self.supervisor.running() {
            self.note(Kind::Normal, "交易程式重開一次，照新的商品跑。", now);
            let events = self.supervisor.request_restart(host, now);
            let _ = self.record(&events, now);
        }
    }

    /// 照現在選的商品，交易程式要用哪一份啟動設定檔。選小台時順便把小台版的兩個檔寫好。
    fn prepare_launch(&self) -> Result<Option<PathBuf>, String> {
        if let Some(error) = &self.choice_error {
            return Err(format!("{error}。請在「設定與捷徑」重新選一次交易商品。"));
        }
        match self.product {
            Product::Micro => Ok(None),
            Product::Mini => match &self.located.launch {
                // 啟動設定檔本身讀不到：上面那一項已經會講，這裡不重複
                Err(_) => Ok(None),
                Ok(launch) => {
                    prepare_mini(&self.located.launch_file, &launch.config, &self.settings)
                        .map(Some)
                        .map_err(|e| format!("準備不出小台的設定，先不開：{e}"))
                }
            },
        }
    }

    /// 開機自動啟動現在有沒有開（外面問 Windows 之後告訴這裡）。
    pub fn set_autostart(&mut self, on: Option<bool>) {
        self.autostart = on;
    }

    /// 可以離開了嗎：正在等交易程式收尾的時候還不行。
    pub fn settled(&self) -> bool {
        !matches!(self.supervisor.phase(), Phase::Stopping { .. })
    }

    /// 這個程式自己講的一句話，放進畫面的紀錄。
    pub fn note(&mut self, kind: Kind, text: &str, now: i64) {
        let at = taipei(now);
        self.book.push(Line {
            date: at.date(),
            time: at.hms(),
            source: OWN_SOURCE.to_string(),
            text: text.to_string(),
            kind,
            repeats: 1,
            record_check: false,
        });
    }

    fn record(&mut self, events: &[Event], now: i64) -> Vec<Toast> {
        let mut toasts = Vec::new();
        for event in events {
            let kind = match event {
                Event::Died { .. }
                | Event::SpawnFailed { .. }
                | Event::Blocked { .. }
                | Event::StopForced { .. }
                | Event::StopProblem { .. }
                | Event::CannotStop => Kind::Trouble,
                Event::Started { .. }
                | Event::Adopted { .. }
                | Event::StopAsked { .. }
                | Event::Stopped { .. } => Kind::Normal,
            };
            self.note(kind, &event_text(event), now);
            toasts.extend(for_event(event));
        }
        toasts
    }

    /// 交易設定檔（launch.toml 指到的那一份）。
    fn trading_config(&self) -> Result<PathBuf, String> {
        match &self.located.launch {
            Ok(launch) => Ok(launch.config.clone()),
            Err(error) => Err(format!("讀不到啟動設定檔，不知道交易設定檔在哪：{error}")),
        }
    }

    /// 交易設定檔裡現在的每日虧損上限（AC16）。
    pub fn loss_limit(&self) -> Result<Option<f64>, String> {
        let config = self.trading_config()?;
        let text = std::fs::read_to_string(&config)
            .map_err(|e| format!("讀不到交易設定檔 {}：{e}", config.display()))?;
        read_limit(&text)
    }

    /// 使用者在畫面上輸入了每日虧損上限：寫進交易設定檔；交易程式在跑就請它收尾、照新的重開。
    pub fn set_loss_limit(
        &mut self,
        value: i64,
        host: &mut dyn Host,
        now: i64,
    ) -> Result<(), String> {
        let before = self.loss_limit()?;
        write_limit(
            &self.trading_config()?,
            value,
            self.settings.loss_limit_max_twd,
        )?;
        // 真單設定檔（有的話）一起改：兩份的風控要一樣（A-009 AC7）
        if let Ok(launch) = &self.located.launch {
            if let Some(live) = &launch.live_config {
                write_limit(live, value, self.settings.loss_limit_max_twd)
                    .map_err(|e| format!("模擬那份改好了，真單那份沒改成：{e}"))?;
            }
        }
        if before == Some(value as f64) {
            return Ok(());
        }
        self.note(Kind::Normal, &format!("每日虧損上限改成 {value} 元。"), now);
        if self.supervisor.running() {
            self.note(Kind::Normal, "交易程式重開一次，照新的上限跑。", now);
            let events = self.supervisor.request_restart(host, now);
            let _ = self.record(&events, now);
        }
        Ok(())
    }

    /// 真單送出有沒有打開（AC17）。
    pub fn live_trading(&self) -> bool {
        matches!(&self.located.launch, Ok(launch) if launch.live_config.is_some())
    }

    /// 使用者在畫面上打開或關掉真單送出：改啟動設定檔、重新讀一次；打開時把每日虧損上限也寫進真單設定檔。
    /// 交易程式在跑就請它收尾、照新的重開。
    pub fn set_live_trading(
        &mut self,
        on: bool,
        host: &mut dyn Host,
        now: i64,
    ) -> Result<(), String> {
        if on == self.live_trading() {
            return Ok(());
        }
        let launch_file = self.located.launch_file.clone();
        if on {
            let live = launch_file
                .parent()
                .unwrap_or_else(|| Path::new("."))
                .join(&self.settings.live_config_file);
            if !live.is_file() {
                return Err(format!("找不到真單設定檔 {}", live.display()));
            }
            if let Some(limit) = self.loss_limit()? {
                write_limit(
                    &live,
                    limit.round() as i64,
                    self.settings.loss_limit_max_twd,
                )?;
            }
        }
        write_on(&launch_file, on, &self.settings.live_config_file)?;
        self.located = locate(&self.settings, self.local_app_data.as_deref());
        self.next_check_at = i64::MIN;
        self.note(
            Kind::Normal,
            if on {
                "真單送出打開了：交易程式會真的把委託送到元大。"
            } else {
                "真單送出關掉了：只跑模擬。"
            },
            now,
        );
        if self.supervisor.running() {
            self.note(Kind::Normal, "交易程式重開一次，照新的設定跑。", now);
            let events = self.supervisor.request_restart(host, now);
            let _ = self.record(&events, now);
        }
        Ok(())
    }

    /// 使用者按「打開交易程式」。
    pub fn start(&mut self) {
        self.supervisor.request_start();
    }

    /// 使用者按「關掉交易程式」（或要結束桌面程式）。這不是停止自動交易，也不會平倉。
    pub fn stop(&mut self, host: &mut dyn Host, now: i64) {
        let events = self.supervisor.request_stop(host, now);
        // 通知留給下一輪的畫面去講就好：使用者自己按的，不用再跳一次
        let _ = self.record(&events, now);
    }

    /// 今天的狀態。交易程式正在換檔的那一瞬間會讀不到：連續 `status_bad_reads` 次都讀不懂才講，之前先用上一份。
    fn day_state(&mut self, day_dir: Option<&Path>, today: &str) -> DayState {
        let Some(day_dir) = day_dir else {
            return DayState::Missing;
        };
        let fresh = read_day(day_dir);
        if let DayState::Broken(_) = fresh {
            self.bad_reads += 1;
            if self.bad_reads < self.settings.status_bad_reads {
                if let Some((day, good)) = &self.good_day {
                    if day == today {
                        return good.clone();
                    }
                }
            }
            return fresh;
        }
        self.bad_reads = 0;
        self.good_day = Some((today.to_string(), fresh.clone()));
        fresh
    }

    /// 看一輪。
    pub fn step(&mut self, host: &mut dyn Host, probe: &mut dyn Probe, now: i64) -> Output {
        let at = taipei(now);
        let today = at.date();
        let yesterday = taipei(now - DAY_S).date();

        if now >= self.next_check_at {
            self.located = locate(&self.settings, self.local_app_data.as_deref());
            self.launch_for_agent = self.prepare_launch();
            self.db_open = Some(probe.port_open(
                &self.settings.db_host,
                self.settings.db_port,
                self.settings.db_timeout_ms,
            ));
            self.next_check_at = now + self.settings.check_every_s;
        }
        let data_dir: Option<PathBuf> = self.located.data_dir().map(Path::to_path_buf);
        let day_dir = data_dir.as_ref().map(|dir| dir.join(&today));

        // 跟著 agent.log（先讀它：這個程式自己講的話才會排在剛讀進來的舊紀錄後面）
        let mut toasts = Vec::new();
        if let Some(dir) = &data_dir {
            match self
                .tail
                .poll(&dir.join(AGENT_LOG), self.settings.log_first_read_bytes)
            {
                Ok(batch) => {
                    self.tail_error = None;
                    for raw in &batch.lines {
                        let line = parse(raw);
                        if !batch.first {
                            toasts.extend(for_line(&line)); // 啟動時讀進來的舊紀錄不發通知
                        }
                        self.book.push(line);
                    }
                }
                Err(e) => {
                    let text = format!("讀不到交易程式的紀錄（{AGENT_LOG}）：{e}");
                    if self.tail_error.as_deref() != Some(text.as_str()) {
                        self.note(Kind::Warn, &text, now);
                    }
                    self.tail_error = Some(text);
                }
            }
        }

        // 顧著交易程式
        let activity = data_dir
            .as_ref()
            .and_then(|dir| activity_age_s(dir, &[today.as_str(), yesterday.as_str()], now));
        let seen = Seen {
            ready: self
                .located
                .ready()
                .and_then(|()| match &self.launch_for_agent {
                    Ok(_) => Ok(()),
                    Err(error) => Err(error.clone()),
                }),
            activity_fresh: activity.is_some_and(|age| age <= self.settings.activity_fresh_s),
            launch_file: self.launch_for_agent.clone().ok().flatten(),
        };
        let events = self.supervisor.tick(host, &seen, now);
        toasts.extend(self.record(&events, now));

        // 今天的狀態、心跳
        let agent = agent_view(self.supervisor.phase(), now);
        let running = self.supervisor.running();
        let heartbeat_age = day_dir
            .as_ref()
            .and_then(|dir| file_age_s(&dir.join(HEARTBEAT_NAME), now));
        let heartbeat = heartbeat_lamp(running, heartbeat_age, self.settings.heartbeat_stale_s);
        let day = self.day_state(day_dir.as_deref(), &today);

        // 開機前檢查
        let session = self.located.session.as_ref().ok();
        let facts = Facts {
            settings_error: self.settings_error.clone(),
            exe_path: self.located.exe.display().to_string(),
            exe_found: self.located.exe_found,
            launch_path: self.located.launch_file.display().to_string(),
            launch_error: self.located.launch.as_ref().err().cloned(),
            data_dir: data_dir.as_ref().map(|dir| dir.display().to_string()),
            data_dir_found: data_dir.as_ref().is_some_and(|dir| dir.is_dir()),
            session_error: match (&self.located.launch, &self.located.session) {
                (Ok(_), Err(error)) => Some(error.clone()),
                _ => None, // 連啟動設定檔都讀不到的話，上面那一項已經講了
            },
            db_open: self.db_open,
            db_addr: format!("{}:{}", self.settings.db_host, self.settings.db_port),
            market: market(&at, session),
            open_hm: open_hm(session),
            agent_running: running,
            ticks_age_s: day_dir
                .as_ref()
                .and_then(|dir| file_age_s(&dir.join(TICKS_NAME), now)),
            autostart: self.autostart,
        };
        let check_list = checks(&facts, self.settings.ticks_stale_s);
        toasts.extend(self.watch.turned_bad(&check_list));
        toasts.retain(|toast| self.throttle.allow(&toast.key, now));

        let console_tail = match self.supervisor.phase() {
            Phase::Blocked { .. } | Phase::Waiting { .. } => {
                last_lines(&self.console_log, self.settings.console_tail_lines)
            }
            _ => Vec::new(),
        };
        let (day_view, day_note) = match &day {
            DayState::Loaded(view) => (Some(view.as_ref().clone()), String::new()),
            DayState::Missing if data_dir.is_none() => {
                (None, "讀不到啟動設定檔，不知道紀錄放在哪。".to_string())
            }
            DayState::Missing => (
                None,
                "今天還沒有狀態：交易程式收到第一筆行情才會寫（開盤前、休市日都是這樣）。"
                    .to_string(),
            ),
            DayState::Broken(error) => (None, error.clone()),
        };
        let (loss_limit, loss_limit_error) = match self.loss_limit() {
            Ok(value) => (value, None),
            Err(error) => (None, Some(error)),
        };
        let snapshot = Snapshot {
            clock: at.hms(),
            lamp: overall(&agent, &heartbeat, &day),
            agent,
            heartbeat,
            day: day_view,
            day_note,
            account: day_dir
                .as_ref()
                .and_then(|dir| read_account(dir, now, self.settings.account_stale_s)),
            checks: check_list,
            record: self
                .book
                .record_checks(&today, self.settings.record_keep_lines),
            log: self.book.lines(),
            console_tail,
            autostart: self.autostart,
            data_dir: data_dir
                .map(|dir| dir.display().to_string())
                .unwrap_or_default(),
            website_url: self.settings.website_url.clone(),
            product: self.product,
            product_label: self.product.label().to_string(),
            live_trading: self.live_trading(),
            loss_limit,
            loss_limit_default: self.settings.loss_limit_default_twd,
            loss_limit_error,
            version: self.version.clone(),
            today,
        };
        Output { snapshot, toasts }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::names::STATUS_NAME;
    use crate::preflight::Level;
    use crate::status::tests::REAL;
    use crate::status::Tone;
    use crate::supervise::tests::FakeHost;
    use std::fs;
    use std::io::Write;
    use std::sync::atomic::{AtomicU32, Ordering};

    struct FakeProbe {
        open: bool,
        asked: Vec<(String, u16)>,
    }

    impl Probe for FakeProbe {
        fn port_open(&mut self, host: &str, port: u16, _timeout_ms: u64) -> bool {
            self.asked.push((host.to_string(), port));
            self.open
        }
    }

    fn probe(open: bool) -> FakeProbe {
        FakeProbe {
            open,
            asked: Vec::new(),
        }
    }

    /// 一個假的安裝：安裝資料夾（exe、launch.toml、交易設定檔）與紀錄資料夾。
    struct World {
        base: PathBuf,
        install: PathBuf,
        data: PathBuf,
        now: i64,
        today: String,
    }

    static SEQ: AtomicU32 = AtomicU32::new(0);

    /// 測試用的「現在」：2000-03-04（星期六）10:00 台北。選週末，檢查結果才不會跟著跑測試的時間變
    /// （盤中跑的話「行情有沒有在進來」會變紅）；選很久以前，測試當場寫的檔案算起來一定是「剛剛才更新」。
    const SATURDAY: i64 = 952_135_200;

    impl World {
        fn new() -> World {
            let n = SEQ.fetch_add(1, Ordering::SeqCst);
            let base =
                std::env::temp_dir().join(format!("shell-core-world-{}-{n}", std::process::id()));
            let _ = fs::remove_dir_all(&base);
            let install = base.join("Programs").join("twquant-agent");
            let data = base.join("data");
            fs::create_dir_all(install.join("configs")).unwrap();
            fs::create_dir_all(&data).unwrap();
            fs::write(install.join("twquant-agent.exe"), b"").unwrap();
            fs::write(
                install.join("configs").join("tmf_sim.toml"),
                "mode = \"sim\"\n[contract]\nsymbol = \"TMF\"\npoint_value = 10.0\ncommission_twd = 15.0\n[session]\nstart = \"08:45:00\"\nend = \"13:45:00\"\n",
            )
            .unwrap();
            fs::write(
                install.join("launch.toml"),
                format!(
                    "config = \"configs/tmf_sim.toml\"\ndir = {:?}\nstrategy = \"momentum\"\n",
                    data.to_string_lossy()
                ),
            )
            .unwrap();
            let now = SATURDAY;
            World {
                today: taipei(now).date(),
                base,
                install,
                data,
                now,
            }
        }

        fn shell(&self) -> Shell {
            self.shell_with(Ok(Product::Micro))
        }

        fn shell_with(&self, choice: Result<Product, String>) -> Shell {
            Shell::new(
                Settings::load(None).unwrap(),
                None,
                Some(self.base.clone()),
                self.base.join("agent-console.log"),
                "test",
                choice,
            )
        }

        fn day_dir(&self) -> PathBuf {
            let dir = self.data.join(&self.today);
            fs::create_dir_all(&dir).unwrap();
            dir
        }

        fn log(&self, text: &str) {
            let mut file = fs::OpenOptions::new()
                .create(true)
                .append(true)
                .open(self.data.join(AGENT_LOG))
                .unwrap();
            file.write_all(text.as_bytes()).unwrap();
        }
    }

    impl Drop for World {
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self.base);
        }
    }

    fn check_level(snapshot: &Snapshot, id: &str) -> Level {
        snapshot
            .checks
            .iter()
            .find(|c| c.id == id)
            .unwrap_or_else(|| panic!("沒有 {id}：{:?}", snapshot.checks))
            .level
    }

    #[test]
    fn test_ac6_first_step_finds_the_install_and_starts_the_agent() {
        let world = World::new();
        let (mut shell, mut host, mut net) = (world.shell(), FakeHost::default(), probe(true));
        let out = shell.step(&mut host, &mut net, world.now);
        assert_eq!(host.spawned, vec![100]);
        assert_eq!(out.snapshot.agent.state, "running");
        assert!(out.snapshot.agent.ours && out.snapshot.agent.can_stop);
        assert_eq!(check_level(&out.snapshot, "agent"), Level::Ok);
        assert_eq!(check_level(&out.snapshot, "launch"), Level::Ok);
        assert_eq!(check_level(&out.snapshot, "db"), Level::Ok);
        assert_eq!(net.asked, vec![("127.0.0.1".to_string(), 5433)]);
        assert_eq!(out.snapshot.data_dir, world.data.display().to_string());
        // 這個程式自己講的話也進紀錄
        let last = out.snapshot.log.last().unwrap();
        assert_eq!(last.source, OWN_SOURCE);
        assert!(last.text.contains("把交易程式開起來了"), "{}", last.text);
        assert!(out.toasts.is_empty(), "{:?}", out.toasts);
    }

    #[test]
    fn test_ac15_micro_starts_exactly_as_before_without_a_launch_file() {
        let world = World::new();
        let (mut shell, mut host, mut net) = (world.shell(), FakeHost::default(), probe(true));
        let out = shell.step(&mut host, &mut net, world.now);
        assert_eq!(host.launch_files, vec![None]);
        assert_eq!(out.snapshot.product_label, "微台");
        assert!(!world.install.join("launch.mini.toml").exists());
    }

    #[test]
    fn test_ac15_mini_starts_with_the_generated_launch_file() {
        let world = World::new();
        let mut shell = world.shell_with(Ok(Product::Mini));
        let (mut host, mut net) = (FakeHost::default(), probe(true));
        let out = shell.step(&mut host, &mut net, world.now);
        let launch = world.install.join("launch.mini.toml");
        assert_eq!(host.launch_files, vec![Some(launch.clone())]);
        assert_eq!(out.snapshot.product_label, "小台");
        let text = fs::read_to_string(&launch).unwrap();
        let config = world.install.join("configs").join("mini_from_desktop.toml");
        assert!(text.contains("mini_from_desktop.toml"), "{text}");
        let made: toml::Table = fs::read_to_string(&config).unwrap().parse().unwrap();
        assert_eq!(made["contract"]["symbol"].as_str(), Some("MXF"));
        // 紀錄資料夾照舊：讀得到同一個地方
        assert_eq!(out.snapshot.data_dir, world.data.display().to_string());
    }

    #[test]
    fn test_ac15_switching_while_running_restarts_it_with_the_new_product() {
        let world = World::new();
        let (mut shell, mut host, mut net) = (world.shell(), FakeHost::default(), probe(true));
        shell.step(&mut host, &mut net, world.now);
        shell.set_product(Product::Mini, &mut host, world.now + 1);
        assert_eq!(host.interrupted, vec![100]);
        host.exited.push((100, Some(0)));
        shell.step(&mut host, &mut net, world.now + 2); // 收尾完了
        let out = shell.step(&mut host, &mut net, world.now + 3);
        assert_eq!(host.spawned, vec![100, 200]);
        assert_eq!(
            host.launch_files,
            vec![None, Some(world.install.join("launch.mini.toml"))]
        );
        let said: Vec<&str> = out.snapshot.log.iter().map(|l| l.text.as_str()).collect();
        assert!(
            said.iter().any(|t| t.contains("交易商品改成小台")),
            "{said:?}"
        );
        // 再換回微台：一樣重開，這次不帶產生的檔
        shell.set_product(Product::Micro, &mut host, world.now + 4);
        host.exited.push((200, Some(0)));
        shell.step(&mut host, &mut net, world.now + 5);
        shell.step(&mut host, &mut net, world.now + 6);
        assert_eq!(host.launch_files.last(), Some(&None));
        // 選一樣的：什麼都不做
        let before = host.interrupted.len();
        shell.set_product(Product::Micro, &mut host, world.now + 7);
        assert_eq!(host.interrupted.len(), before);
    }

    #[test]
    fn test_ac15_switching_while_stopped_does_not_start_it() {
        let world = World::new();
        let (mut shell, mut host, mut net) = (world.shell(), FakeHost::default(), probe(true));
        shell.step(&mut host, &mut net, world.now);
        shell.stop(&mut host, world.now + 1);
        host.exited.push((100, Some(0)));
        shell.step(&mut host, &mut net, world.now + 2);
        shell.set_product(Product::Mini, &mut host, world.now + 3);
        shell.step(&mut host, &mut net, world.now + 4);
        assert_eq!(host.spawned, vec![100]);
        shell.start();
        shell.step(&mut host, &mut net, world.now + 60);
        assert_eq!(
            host.launch_files.last(),
            Some(&Some(world.install.join("launch.mini.toml")))
        );
    }

    #[test]
    fn test_ac15_a_choice_that_cannot_be_read_blocks_until_chosen_again() {
        let world = World::new();
        let mut shell = world.shell_with(Err("記住的交易商品格式不對".to_string()));
        let (mut host, mut net) = (FakeHost::default(), probe(true));
        let out = shell.step(&mut host, &mut net, world.now);
        assert!(host.spawned.is_empty());
        assert_eq!(out.snapshot.agent.state, "blocked");
        assert!(
            out.snapshot
                .agent
                .lamp
                .detail
                .contains("重新選一次交易商品"),
            "{}",
            out.snapshot.agent.lamp.detail
        );
        shell.set_product(Product::Micro, &mut host, world.now + 1);
        shell.step(&mut host, &mut net, world.now + 2);
        assert_eq!(host.spawned, vec![100]);
    }

    #[test]
    fn test_ac15_mini_that_cannot_be_prepared_blocks_with_the_reason() {
        let world = World::new();
        fs::write(
            world.install.join("configs").join("tmf_sim.toml"),
            "mode = \"sim\"\n[contract]\nsymbol = \"TXF\"\n[session]\nstart = \"08:45:00\"\nend = \"13:45:00\"\n",
        )
        .unwrap();
        let mut shell = world.shell_with(Ok(Product::Mini));
        let (mut host, mut net) = (FakeHost::default(), probe(true));
        let out = shell.step(&mut host, &mut net, world.now);
        assert!(host.spawned.is_empty());
        assert!(
            out.snapshot.agent.lamp.detail.contains("TXF"),
            "{}",
            out.snapshot.agent.lamp.detail
        );
    }

    #[test]
    fn test_ac3_todays_status_file_is_shown_and_missing_is_not_an_error() {
        let world = World::new();
        let (mut shell, mut host, mut net) = (world.shell(), FakeHost::default(), probe(true));
        let out = shell.step(&mut host, &mut net, world.now);
        assert_eq!(out.snapshot.day, None);
        assert!(
            out.snapshot.day_note.contains("今天還沒有狀態"),
            "{}",
            out.snapshot.day_note
        );
        assert_eq!(out.snapshot.lamp.tone, Tone::Off);

        fs::write(world.day_dir().join(STATUS_NAME), REAL).unwrap();
        let out = shell.step(&mut host, &mut net, world.now + 1);
        let day = out.snapshot.day.expect("讀得到狀態檔");
        assert_eq!((day.lamp.label.as_str(), day.fills.len()), ("已收盤", 4));
        assert_eq!(out.snapshot.lamp.label, "已收盤");
    }

    #[test]
    fn test_ac3_a_garbled_status_file_is_tolerated_briefly_then_reported() {
        let world = World::new();
        let (mut shell, mut host, mut net) = (world.shell(), FakeHost::default(), probe(true));
        let path = world.day_dir().join(STATUS_NAME);
        fs::write(&path, REAL).unwrap();
        assert!(shell
            .step(&mut host, &mut net, world.now)
            .snapshot
            .day
            .is_some());
        fs::write(&path, "{\"schema\": 1, \"da").unwrap();
        // 預設連續 3 次才講：前兩次先用上一份
        assert!(shell
            .step(&mut host, &mut net, world.now + 1)
            .snapshot
            .day
            .is_some());
        assert!(shell
            .step(&mut host, &mut net, world.now + 2)
            .snapshot
            .day
            .is_some());
        let out = shell.step(&mut host, &mut net, world.now + 3);
        assert_eq!(out.snapshot.day, None);
        assert!(
            out.snapshot.day_note.contains("讀不懂"),
            "{}",
            out.snapshot.day_note
        );
        assert_eq!(out.snapshot.lamp.tone, Tone::Warn);
        // 好了就馬上恢復
        fs::write(&path, REAL).unwrap();
        assert!(shell
            .step(&mut host, &mut net, world.now + 4)
            .snapshot
            .day
            .is_some());
    }

    #[test]
    fn test_ac4_log_lines_and_todays_record_checks_reach_the_screen() {
        let world = World::new();
        let (mut shell, mut host, mut net) = (world.shell(), FakeHost::default(), probe(true));
        let today = &world.today;
        world.log(&format!(
            "2026-01-02 13:47:00 [ticks] 13:47:00 ※ 以前某一天的檢查\n\
             {today} 08:44:45 [run] 08:44:45 還沒開盤（08:45 開盤），等行情中。\n\
             {today} 08:45:45 [run] 08:45:45 還沒開盤（08:45 開盤），等行情中。\n\
             {today} 08:47:00 [ticks] 08:47:00 ※ 今天的行情檢查過了：08:45:00～08:47:00 共 3385 筆，沒有發現漏錄。\n"
        ));
        let out = shell.step(&mut host, &mut net, world.now);
        let texts: Vec<&str> = out
            .snapshot
            .record
            .iter()
            .map(|l| l.text.as_str())
            .collect();
        assert_eq!(
            texts,
            vec!["今天的行情檢查過了：08:45:00～08:47:00 共 3385 筆，沒有發現漏錄。"]
        );
        let waiting: Vec<&Line> = out
            .snapshot
            .log
            .iter()
            .filter(|l| l.text.starts_with("還沒開盤"))
            .collect();
        assert_eq!((waiting.len(), waiting[0].repeats), (1, 2));
    }

    #[test]
    fn test_ac10_old_log_lines_read_at_startup_do_not_raise_toasts_but_new_ones_do() {
        let world = World::new();
        let (mut shell, mut host, mut net) = (world.shell(), FakeHost::default(), probe(true));
        let today = &world.today;
        let warning = format!(
            "{today} 20:22:02 [ticks] 20:22:01 ※ ⚠ 讀不到行情資料庫，沒辦法檢查今天有沒有漏錄\n"
        );
        world.log(&warning);
        let out = shell.step(&mut host, &mut net, world.now);
        assert!(out.toasts.is_empty(), "舊紀錄不該通知：{:?}", out.toasts);

        world.log(&format!(
            "{today} 20:30:00 [ticks] 20:30:00 ※ ⚠ 今天的行情可能有漏錄：行情停在 10:00:00\n"
        ));
        let out = shell.step(&mut host, &mut net, world.now + 1);
        assert_eq!(out.toasts.len(), 1);
        assert_eq!(out.toasts[0].title, "行情可能漏錄");

        // 一模一樣的再來一次：這段時間內不重複
        world.log(&format!(
            "{today} 20:31:00 [ticks] 20:31:00 ※ ⚠ 今天的行情可能有漏錄：行情停在 10:00:00\n"
        ));
        let out = shell.step(&mut host, &mut net, world.now + 2);
        assert!(out.toasts.is_empty(), "{:?}", out.toasts);
    }

    #[test]
    fn test_ac8_database_down_is_shown_and_told_once() {
        let world = World::new();
        let (mut shell, mut host, mut net) = (world.shell(), FakeHost::default(), probe(false));
        let out = shell.step(&mut host, &mut net, world.now);
        assert_eq!(check_level(&out.snapshot, "db"), Level::Bad);
        let titles: Vec<&str> = out.toasts.iter().map(|t| t.title.as_str()).collect();
        assert!(titles.contains(&"本機資料庫有問題"), "{titles:?}");
        // 交易程式照樣開（它自己會一直重試資料庫）
        assert_eq!(host.spawned, vec![100]);
        // 還是連不到：不再講；而且不是每一輪都去連（預設每 5 秒）
        for second in 1..5 {
            let out = shell.step(&mut host, &mut net, world.now + second);
            assert!(out.toasts.iter().all(|t| t.title != "本機資料庫有問題"));
        }
        assert_eq!(net.asked.len(), 1);
        shell.step(&mut host, &mut net, world.now + 5);
        assert_eq!(net.asked.len(), 2);
    }

    #[test]
    fn test_ac5_fresh_heartbeat_in_todays_folder_means_do_not_start_another() {
        let world = World::new();
        let (mut shell, mut host, mut net) = (world.shell(), FakeHost::default(), probe(true));
        fs::write(world.day_dir().join(HEARTBEAT_NAME), "x").unwrap();
        let out = shell.step(&mut host, &mut net, world.now);
        assert!(host.spawned.is_empty());
        assert_eq!(out.snapshot.agent.state, "running");
        assert!(!out.snapshot.agent.ours && !out.snapshot.agent.can_stop);
        assert_eq!(out.snapshot.heartbeat.tone, Tone::Ok);
    }

    #[test]
    fn test_ac6_missing_install_blocks_with_a_plain_reason_and_recovers() {
        let world = World::new();
        fs::remove_file(world.install.join("twquant-agent.exe")).unwrap();
        let (mut shell, mut host, mut net) = (world.shell(), FakeHost::default(), probe(true));
        let out = shell.step(&mut host, &mut net, world.now);
        assert!(host.spawned.is_empty());
        assert_eq!(out.snapshot.agent.state, "blocked");
        assert_eq!(check_level(&out.snapshot, "agent"), Level::Bad);
        assert_eq!(out.snapshot.lamp.tone, Tone::Warn);
        assert!(
            out.toasts.iter().any(|t| t.title == "交易程式沒有在跑"),
            "{:?}",
            out.toasts
        );
        // 裝好之後，下一次檢查就自己開
        fs::write(world.install.join("twquant-agent.exe"), b"").unwrap();
        shell.step(&mut host, &mut net, world.now + 5);
        assert_eq!(host.spawned, vec![100]);
    }

    #[test]
    fn test_ac1_broken_launch_file_is_named_and_nothing_is_started() {
        let world = World::new();
        fs::write(
            world.install.join("launch.toml"),
            "config = \"configs/tmf_sim.toml\"\n",
        )
        .unwrap();
        let (mut shell, mut host, mut net) = (world.shell(), FakeHost::default(), probe(true));
        let out = shell.step(&mut host, &mut net, world.now);
        assert!(host.spawned.is_empty());
        let launch = out
            .snapshot
            .checks
            .iter()
            .find(|c| c.id == "launch")
            .unwrap();
        assert_eq!(launch.level, Level::Bad);
        assert!(
            launch.detail.contains("launch.toml") && launch.detail.contains("dir"),
            "{}",
            launch.detail
        );
        assert!(out.snapshot.day_note.contains("不知道紀錄放在哪"));
    }

    #[test]
    fn test_ac7_stop_then_settle_then_start_again() {
        let world = World::new();
        let (mut shell, mut host, mut net) = (world.shell(), FakeHost::default(), probe(true));
        shell.step(&mut host, &mut net, world.now);
        shell.stop(&mut host, world.now + 1);
        assert_eq!(host.interrupted, vec![100]);
        assert!(!shell.settled());
        let out = shell.step(&mut host, &mut net, world.now + 2);
        assert_eq!(out.snapshot.agent.state, "stopping");
        host.exited.push((100, Some(0)));
        let out = shell.step(&mut host, &mut net, world.now + 3);
        assert_eq!(out.snapshot.agent.state, "off");
        assert!(shell.settled());
        assert!(
            out.toasts.is_empty(),
            "自己按的關掉不用通知：{:?}",
            out.toasts
        );
        // 關掉之後不會自己再開
        shell.step(&mut host, &mut net, world.now + 60);
        assert_eq!(host.spawned, vec![100]);
        shell.start();
        shell.step(&mut host, &mut net, world.now + 61);
        assert_eq!(host.spawned, vec![100, 200]);
    }

    #[test]
    fn test_ac6_agent_death_is_logged_told_and_restarted() {
        let world = World::new();
        let (mut shell, mut host, mut net) = (world.shell(), FakeHost::default(), probe(true));
        shell.step(&mut host, &mut net, world.now);
        fs::write(
            world.base.join("agent-console.log"),
            "ConfigError: 設定檔少了 [agent]\n",
        )
        .unwrap();
        host.exited.push((100, Some(1)));
        let out = shell.step(&mut host, &mut net, world.now + 1);
        assert_eq!(out.toasts.len(), 1);
        assert_eq!(out.toasts[0].title, "交易程式自己結束了");
        assert_eq!(out.snapshot.agent.state, "waiting");
        assert_eq!(
            out.snapshot.console_tail,
            vec!["ConfigError: 設定檔少了 [agent]"]
        );
        let out = shell.step(&mut host, &mut net, world.now + 3);
        assert_eq!(host.spawned, vec![100, 200]);
        assert!(out.snapshot.console_tail.is_empty());
    }

    #[test]
    fn test_ac1_broken_user_settings_show_up_as_a_check() {
        let world = World::new();
        let mut shell = Shell::new(
            Settings::load(None).unwrap(),
            Some("設定檔有不認得的項目：db_prot".to_string()),
            Some(world.base.clone()),
            world.base.join("agent-console.log"),
            "test",
            Ok(Product::Micro),
        );
        let (mut host, mut net) = (FakeHost::default(), probe(true));
        let out = shell.step(&mut host, &mut net, world.now);
        assert_eq!(check_level(&out.snapshot, "settings"), Level::Bad);
    }

    #[test]
    fn test_ac12_autostart_state_is_passed_through_to_the_screen() {
        let world = World::new();
        let (mut shell, mut host, mut net) = (world.shell(), FakeHost::default(), probe(true));
        shell.set_autostart(Some(false));
        let out = shell.step(&mut host, &mut net, world.now);
        assert_eq!(out.snapshot.autostart, Some(false));
        assert_eq!(check_level(&out.snapshot, "autostart"), Level::Warn);
    }
}
