//! 跟著 `agent.log` 讀（AC4）：只讀新寫的、只收寫完的整行；每行分類；連續重複的收成一行。
//!
//! `agent.log` 每一行長這樣（`autotrade/cli.py` 的 `agent_log`、`agent.py` 的 `_echo`）：
//! `2026-12-03 09:44:58 [run] 09:44:57  S000001 BUY 1 口 …`
//! 最前面是 agent 寫下這一行的時間；`[run]` 是哪一支程序印的（agent 自己講的話沒有這一段）；
//! 後面那個時間是那支程序自己印的（比較接近事情發生的時間）。

use std::collections::VecDeque;
use std::fs::File;
use std::io::{self, Read, Seek, SeekFrom};
use std::path::Path;

use serde::Serialize;

use crate::names::{HEADLINE, REMOTE_MARK, TROUBLE_MARKS, WARN_MARK};

/// 一行紀錄是哪一種。
#[derive(Serialize, Clone, Copy, Debug, PartialEq, Eq)]
#[serde(rename_all = "lowercase")]
pub enum Kind {
    /// 一般
    Normal,
    /// 漏錄檢查，沒問題
    Check,
    /// 警告（含有問題的漏錄檢查）
    Warn,
    /// 某一支程序自己結束了
    Trouble,
    /// 收到遠端操作
    Remote,
}

/// 整理過的一行。
#[derive(Serialize, Clone, Debug, PartialEq, Eq)]
pub struct Line {
    /// `2026-12-03`；這一行沒有日期時間的話是空的
    pub date: String,
    /// `09:44:57`：程序自己印的時間優先，沒有就用 agent 寫下的時間
    pub time: String,
    /// `run`、`ticks`、`watchdog`…；agent 自己講的話是空的
    pub source: String,
    pub text: String,
    pub kind: Kind,
    /// 連續出現幾次（1＝只有這一次）
    pub repeats: u32,
    /// 是不是漏錄檢查（帶 `※`）
    pub record_check: bool,
}

fn is_digits(text: &str, at: &[usize]) -> bool {
    let bytes = text.as_bytes();
    at.iter()
        .all(|i| bytes.get(*i).is_some_and(u8::is_ascii_digit))
}

/// `2026-12-03 09:44:58`
fn is_stamp(text: &str) -> bool {
    let bytes = text.as_bytes();
    bytes.len() == 19
        && is_digits(text, &[0, 1, 2, 3, 5, 6, 8, 9, 11, 12, 14, 15, 17, 18])
        && bytes[4] == b'-'
        && bytes[7] == b'-'
        && bytes[10] == b' '
        && bytes[13] == b':'
        && bytes[16] == b':'
}

/// `09:44:57`
fn is_clock(text: &str) -> bool {
    let bytes = text.as_bytes();
    bytes.len() == 8 && is_digits(text, &[0, 1, 3, 4, 6, 7]) && bytes[2] == b':' && bytes[5] == b':'
}

fn kind_of(text: &str) -> Kind {
    let warn = text.contains(WARN_MARK);
    if text.contains(HEADLINE) {
        if warn {
            Kind::Warn
        } else {
            Kind::Check
        }
    } else if TROUBLE_MARKS.iter().any(|mark| text.contains(mark)) {
        Kind::Trouble
    } else if warn {
        Kind::Warn
    } else if text.contains(REMOTE_MARK) {
        Kind::Remote
    } else {
        Kind::Normal
    }
}

/// 把 `agent.log` 的一行拆開、分類。拆不出日期時間或來源的就整行當內容，不丟。
pub fn parse(raw: &str) -> Line {
    let raw = raw.trim_end();
    let (date, stamp_time, rest) = match (raw.get(..19), raw.get(19..)) {
        (Some(stamp), Some(rest))
            if is_stamp(stamp) && (rest.is_empty() || rest.starts_with(' ')) =>
        {
            (&stamp[..10], &stamp[11..], rest.trim_start())
        }
        _ => ("", "", raw),
    };
    let (source, rest) = match rest.strip_prefix('[').and_then(|r| r.split_once(']')) {
        Some((name, after))
            if !name.is_empty() && name.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_') =>
        {
            (name, after.trim_start())
        }
        _ => ("", rest),
    };
    let (time, rest) = match (rest.get(..8), rest.get(8..)) {
        (Some(clock), Some(after))
            if is_clock(clock) && (after.is_empty() || after.starts_with(' ')) =>
        {
            (clock, after.trim_start())
        }
        _ => (stamp_time, rest),
    };
    let kind = kind_of(rest);
    let text = rest.replace(HEADLINE, "").replace(WARN_MARK, "");
    Line {
        date: date.to_string(),
        time: time.to_string(),
        source: source.to_string(),
        text: text.trim().to_string(),
        kind,
        repeats: 1,
        record_check: rest.contains(HEADLINE),
    }
}

/// 一次讀到的新行。`first`＝這是剛打開時讀進來的舊紀錄（不該為它發通知）。
#[derive(Debug, PartialEq, Eq)]
pub struct Batch {
    pub lines: Vec<String>,
    pub first: bool,
}

/// 記得上次讀到哪裡。
#[derive(Debug, Default)]
pub struct Tail {
    opened: bool,
    offset: u64,
    partial: Vec<u8>,
}

impl Tail {
    pub fn new() -> Tail {
        Tail::default()
    }

    /// 讀這次新寫的整行。檔案還不存在＝沒有新行（等它出現）。檔案變短＝被換掉了，從頭讀。
    pub fn poll(&mut self, path: &Path, first_read_bytes: u64) -> io::Result<Batch> {
        let mut file = match File::open(path) {
            Ok(file) => file,
            Err(e) if e.kind() == io::ErrorKind::NotFound => {
                return Ok(Batch {
                    lines: Vec::new(),
                    first: false,
                });
            }
            Err(e) => return Err(e),
        };
        let len = file.metadata()?.len();
        let first = !self.opened;
        let mut drop_head = false;
        if first {
            self.opened = true;
            self.offset = len.saturating_sub(first_read_bytes);
            drop_head = self.offset > 0; // 從中間開始讀：第一段是半行，不要
        } else if len < self.offset {
            self.offset = 0;
            self.partial.clear();
        }
        let mut data = Vec::new();
        if len > self.offset {
            file.seek(SeekFrom::Start(self.offset))?;
            file.by_ref()
                .take(len - self.offset)
                .read_to_end(&mut data)?;
            self.offset += data.len() as u64;
        }
        let mut buffer = std::mem::take(&mut self.partial);
        buffer.extend_from_slice(&data);
        let mut pieces: Vec<&[u8]> = buffer.split(|byte| *byte == b'\n').collect();
        let rest = pieces.pop().unwrap_or_default().to_vec();
        if drop_head && !pieces.is_empty() {
            pieces.remove(0);
        }
        let lines = pieces
            .iter()
            .map(|piece| String::from_utf8_lossy(piece).trim_end().to_string())
            .filter(|line| !line.is_empty())
            .collect();
        self.partial = rest;
        Ok(Batch { lines, first })
    }
}

/// 畫面上的紀錄：最多留 `keep` 行，連續重複的同一句收成一行。
#[derive(Debug)]
pub struct Book {
    keep: usize,
    lines: VecDeque<Line>,
}

impl Book {
    pub fn new(keep: usize) -> Book {
        Book {
            keep: keep.max(1),
            lines: VecDeque::new(),
        }
    }

    /// 加一行。跟上一行同一支程序、同一句話（只有時間不同）就不多一行，只把次數加一、時間換成新的。
    pub fn push(&mut self, line: Line) {
        if let Some(last) = self.lines.back_mut() {
            if last.source == line.source && last.text == line.text && last.kind == line.kind {
                last.repeats += 1;
                last.date = line.date;
                last.time = line.time;
                return;
            }
        }
        self.lines.push_back(line);
        while self.lines.len() > self.keep {
            self.lines.pop_front();
        }
    }

    /// 全部的行，舊的在前。
    pub fn lines(&self) -> Vec<Line> {
        self.lines.iter().cloned().collect()
    }

    /// 某一天的漏錄檢查，最多最後 `keep` 行，舊的在前。
    pub fn record_checks(&self, date: &str, keep: usize) -> Vec<Line> {
        let found: Vec<Line> = self
            .lines
            .iter()
            .filter(|line| line.record_check && line.date == date)
            .cloned()
            .collect();
        let skip = found.len().saturating_sub(keep);
        found.into_iter().skip(skip).collect()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;
    use std::io::Write;

    fn temp_file(name: &str) -> std::path::PathBuf {
        let dir =
            std::env::temp_dir().join(format!("shell-core-logtail-{}-{name}", std::process::id()));
        fs::create_dir_all(&dir).unwrap();
        let path = dir.join("agent.log");
        let _ = fs::remove_file(&path);
        path
    }

    fn append(path: &Path, text: &str) {
        let mut file = fs::OpenOptions::new()
            .create(true)
            .append(true)
            .open(path)
            .unwrap();
        file.write_all(text.as_bytes()).unwrap();
    }

    #[test]
    fn test_ac4_real_lines_split_into_time_source_and_text() {
        // 這幾行是 2026-12-03 這台電腦上 agent.log 裡真的有的
        let fill = parse("2026-12-03 09:44:58 [run] 09:44:57  S000001 BUY 1 口 MOMENTUM/INITIAL_BREAKOUT 結構停損 41510.4");
        assert_eq!(
            (
                fill.date.as_str(),
                fill.time.as_str(),
                fill.source.as_str(),
                fill.kind
            ),
            ("2026-12-03", "09:44:57", "run", Kind::Normal)
        );
        assert_eq!(
            fill.text,
            "S000001 BUY 1 口 MOMENTUM/INITIAL_BREAKOUT 結構停損 41510.4"
        );

        let own = parse("2026-12-03 00:00:00 00:00:00 換日：收掉昨天的程序，開 2026-12-03 的");
        assert_eq!((own.source.as_str(), own.time.as_str()), ("", "00:00:00"));
        assert_eq!(own.text, "換日：收掉昨天的程序，開 2026-12-03 的");

        let no_inner = parse("2026-12-03 13:46:00 [run] 收盤結算完了：今天不再交易；繼續聽指令到半夜（按「啟動」會回報今天已經收盤）。");
        assert_eq!(
            (no_inner.time.as_str(), no_inner.source.as_str()),
            ("13:46:00", "run")
        );
    }

    #[test]
    fn test_ac4_lines_are_sorted_into_five_kinds() {
        let ok = parse("2026-12-03 13:47:01 [ticks] 13:47:00 ※ 今天的行情檢查過了：08:45:00～13:44:59 共 164487 筆，沒有發現漏錄。");
        assert_eq!((ok.kind, ok.record_check), (Kind::Check, true));
        assert_eq!(
            ok.text,
            "今天的行情檢查過了：08:45:00～13:44:59 共 164487 筆，沒有發現漏錄。"
        );

        let missed = parse("2026-11-30 20:22:02 [ticks] 20:22:01 ※ ⚠ 讀不到行情資料庫，沒辦法檢查今天有沒有漏錄，而且這段時間的行情很可能正在漏：本機資料庫（Docker）有開嗎？");
        assert_eq!((missed.kind, missed.record_check), (Kind::Warn, true));
        assert!(
            missed.text.starts_with("讀不到行情資料庫"),
            "{}",
            missed.text
        );

        let died = parse("2026-11-29 00:55:58 00:55:58 run 自己結束了（結束碼 3221226091，活了 1 秒）：4 秒後重開。原因看 run.log");
        assert_eq!((died.kind, died.record_check), (Kind::Trouble, false));

        let remote =
            parse("2026-12-03 09:38:41 [run] 09:38:40  收到遠端啟動（第 84 號，09:38:39 按下）");
        assert_eq!(remote.kind, Kind::Remote);

        let plain = parse("2026-12-03 08:44:45 [run] 08:44:45 還沒開盤（08:45 開盤），等行情中。");
        assert_eq!(plain.kind, Kind::Normal);
    }

    #[test]
    fn test_ac4_a_line_that_does_not_fit_the_shape_is_kept_whole() {
        let odd = parse("Traceback (most recent call last):");
        assert_eq!(
            (odd.date.as_str(), odd.time.as_str(), odd.source.as_str()),
            ("", "", "")
        );
        assert_eq!(odd.text, "Traceback (most recent call last):");
        // 中文字不會被切在半個字上
        let chinese = parse("交易 agent 開始（TMF、策略 momentum、模擬）：每天從待命開始");
        assert_eq!(
            chinese.text,
            "交易 agent 開始（TMF、策略 momentum、模擬）：每天從待命開始"
        );
        let bracket = parse("2026-12-03 09:00:00 [不是 來源] 內容");
        assert_eq!(
            (bracket.source.as_str(), bracket.text.as_str()),
            ("", "[不是 來源] 內容")
        );
    }

    #[test]
    fn test_ac4_tail_reads_only_new_whole_lines() {
        let path = temp_file("new-lines");
        let mut tail = Tail::new();
        // 檔案還沒有：沒有新行，也還不算「打開過」
        assert_eq!(
            tail.poll(&path, 1000).unwrap(),
            Batch {
                lines: vec![],
                first: false
            }
        );

        append(&path, "第一行\n第二行\n半");
        let batch = tail.poll(&path, 1000).unwrap();
        assert_eq!(
            (batch.lines, batch.first),
            (vec!["第一行".to_string(), "第二行".to_string()], true)
        );

        // 沒有新東西
        assert_eq!(
            tail.poll(&path, 1000).unwrap(),
            Batch {
                lines: vec![],
                first: false
            }
        );

        // 半行寫完了，再多一行（含 Windows 的換行）
        append(&path, "行寫完\r\n第四行\n");
        let batch = tail.poll(&path, 1000).unwrap();
        assert_eq!(
            (batch.lines, batch.first),
            (vec!["半行寫完".to_string(), "第四行".to_string()], false)
        );
    }

    #[test]
    fn test_ac4_first_read_takes_only_the_end_and_drops_the_cut_line() {
        let path = temp_file("first-read");
        append(&path, "aaaaaaaaaa\nbbbbbbbbbb\ncccccccccc\n");
        let mut tail = Tail::new();
        // 最後 15 個位元組從第二行中間開始：那半行不要
        let batch = tail.poll(&path, 15).unwrap();
        assert_eq!(
            (batch.lines, batch.first),
            (vec!["cccccccccc".to_string()], true)
        );
    }

    #[test]
    fn test_ac4_a_file_that_got_shorter_is_read_again_from_the_start() {
        let path = temp_file("shorter");
        append(&path, "舊的一\n舊的二\n舊的三\n");
        let mut tail = Tail::new();
        tail.poll(&path, 1000).unwrap();
        fs::write(&path, "新的\n").unwrap();
        assert_eq!(
            tail.poll(&path, 1000).unwrap().lines,
            vec!["新的".to_string()]
        );
    }

    #[test]
    fn test_ac4_repeated_lines_collapse_into_one_with_a_count() {
        let mut book = Book::new(10);
        for minute in 40..45 {
            book.push(parse(&format!(
                "2026-12-03 08:{minute}:45 [run] 08:{minute}:45 還沒開盤（08:45 開盤），等行情中。"
            )));
        }
        book.push(parse(
            "2026-12-03 08:47:00 [ticks] 08:47:00 ※ 今天的行情檢查過了：沒有發現漏錄。",
        ));
        let lines = book.lines();
        assert_eq!(lines.len(), 2);
        assert_eq!((lines[0].repeats, lines[0].time.as_str()), (5, "08:44:45"));
        assert_eq!(lines[1].repeats, 1);
    }

    #[test]
    fn test_ac4_same_words_from_another_process_do_not_collapse() {
        let mut book = Book::new(10);
        book.push(parse("2026-12-03 09:00:00 [run] 09:00:00 一樣的話"));
        book.push(parse("2026-12-03 09:00:01 [watchdog] 09:00:01 一樣的話"));
        assert_eq!(book.lines().len(), 2);
    }

    #[test]
    fn test_ac4_book_keeps_only_the_newest_lines() {
        let mut book = Book::new(3);
        for n in 0..5 {
            book.push(parse(&format!("2026-12-03 09:00:0{n} 第 {n} 行")));
        }
        let texts: Vec<String> = book.lines().into_iter().map(|line| line.text).collect();
        assert_eq!(texts, vec!["第 2 行", "第 3 行", "第 4 行"]);
    }

    #[test]
    fn test_ac4_record_checks_are_todays_only_and_capped() {
        let mut book = Book::new(50);
        book.push(parse("2026-12-02 13:47:00 [ticks] 13:47:00 ※ 昨天的檢查"));
        book.push(parse("2026-12-03 08:47:00 [ticks] 08:47:00 ※ 開盤後的檢查"));
        book.push(parse("2026-12-03 09:00:00 [run] 09:00:00 不是檢查"));
        book.push(parse(
            "2026-12-03 13:47:01 [ticks] 13:47:00 ※ ⚠ 收盤後的檢查",
        ));
        let today: Vec<String> = book
            .record_checks("2026-12-03", 6)
            .into_iter()
            .map(|line| line.text)
            .collect();
        assert_eq!(today, vec!["開盤後的檢查", "收盤後的檢查"]);
        assert_eq!(book.record_checks("2026-12-03", 1)[0].text, "收盤後的檢查");
    }
}
