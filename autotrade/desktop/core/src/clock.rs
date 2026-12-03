//! 台北時間（AC2）。只用標準函式庫：台北固定比 UTC 快 8 小時，沒有日光節約，所以不需要時區資料庫。

use std::time::{SystemTime, UNIX_EPOCH};

/// 台北時間比 UTC 快幾秒。這是曆法，不是可以調的參數。
const TAIPEI_OFFSET_S: i64 = 8 * 3600;
const DAY_S: i64 = 86_400;

/// 台北的某一刻：日期、今天的第幾秒、星期幾（0＝星期一）。
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct TaipeiTime {
    pub year: i64,
    pub month: u32,
    pub day: u32,
    pub second_of_day: u32,
    pub weekday: u32,
}

impl TaipeiTime {
    /// `2026-12-03`：每天的資料夾就叫這個名字。
    pub fn date(&self) -> String {
        format!("{:04}-{:02}-{:02}", self.year, self.month, self.day)
    }

    /// `21:20:58`
    pub fn hms(&self) -> String {
        hms(self.second_of_day)
    }

    /// 星期六、日。
    pub fn is_weekend(&self) -> bool {
        self.weekday >= 5
    }
}

/// 從 1970 起算的秒數換成台北時間。
pub fn taipei(unix_s: i64) -> TaipeiTime {
    let local = unix_s + TAIPEI_OFFSET_S;
    let days = local.div_euclid(DAY_S);
    let (year, month, day) = civil(days);
    TaipeiTime {
        year,
        month,
        day,
        second_of_day: local.rem_euclid(DAY_S) as u32,
        // 1970-01-01 是星期四
        weekday: (days + 3).rem_euclid(7) as u32,
    }
}

/// 從 1970-01-01 起算的天數換成年月日（Howard Hinnant 的 civil_from_days）。
fn civil(days: i64) -> (i64, u32, u32) {
    let z = days + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z.rem_euclid(146_097);
    let yoe = (doe - doe / 1_460 + doe / 36_524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let day = (doy - (153 * mp + 2) / 5 + 1) as u32;
    let month = (if mp < 10 { mp + 3 } else { mp - 9 }) as u32;
    let year = yoe + era * 400 + i64::from(month <= 2);
    (year, month, day)
}

/// 現在是 1970 起算的第幾秒。
pub fn unix_now() -> i64 {
    unix_of(SystemTime::now())
}

/// 檔案的修改時間之類的 `SystemTime` 換成秒數。
pub fn unix_of(time: SystemTime) -> i64 {
    match time.duration_since(UNIX_EPOCH) {
        Ok(after) => after.as_secs() as i64,
        Err(before) => -(before.duration().as_secs() as i64),
    }
}

/// 一天裡的第幾秒 → `08:45:00`。
pub fn hms(second_of_day: u32) -> String {
    format!(
        "{:02}:{:02}:{:02}",
        second_of_day / 3600,
        second_of_day / 60 % 60,
        second_of_day % 60
    )
}

/// 一天裡的第幾秒 → `08:45`。
pub fn hm(second_of_day: u32) -> String {
    format!("{:02}:{:02}", second_of_day / 3600, second_of_day / 60 % 60)
}

/// `08:45:00` 或 `08:45` → 一天裡的第幾秒。
pub fn parse_hms(text: &str) -> Result<u32, String> {
    let bad = || format!("時間要寫成 08:45:00 或 08:45，拿到 {text:?}");
    let parts: Vec<&str> = text.trim().split(':').collect();
    if parts.len() != 2 && parts.len() != 3 {
        return Err(bad());
    }
    let mut numbers = [0u32; 3];
    for (slot, part) in numbers.iter_mut().zip(&parts) {
        if part.len() != 2 || !part.bytes().all(|b| b.is_ascii_digit()) {
            return Err(bad());
        }
        *slot = part.parse::<u32>().map_err(|_| bad())?;
    }
    let [hour, minute, second] = numbers;
    if hour > 23 || minute > 59 || second > 59 {
        return Err(bad());
    }
    Ok(hour * 3600 + minute * 60 + second)
}

/// 一段時間有多長：`45 秒`、`3 分鐘`、`2 小時 5 分`。
pub fn span_text(seconds: i64) -> String {
    let seconds = seconds.max(0);
    if seconds < 60 {
        format!("{seconds} 秒")
    } else if seconds < 3600 {
        format!("{} 分鐘", seconds / 60)
    } else if seconds < DAY_S {
        format!("{} 小時 {} 分", seconds / 3600, seconds / 60 % 60)
    } else {
        format!("{} 天", seconds / DAY_S)
    }
}

/// 多久以前：`45 秒前`。
pub fn age_text(seconds: i64) -> String {
    format!("{}前", span_text(seconds))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_ac2_unix_seconds_become_taipei_date_and_weekday() {
        // 對照值用 Python 的 datetime（UTC+8）算出來
        let t = taipei(1_796_227_200);
        assert_eq!(
            (t.date().as_str(), t.hms().as_str(), t.weekday),
            ("2026-12-03", "00:00:00", 3)
        );
        let t = taipei(1_796_304_058);
        assert_eq!(
            (t.date().as_str(), t.hms().as_str()),
            ("2026-12-03", "21:20:58")
        );
        let t = taipei(1_709_222_399);
        assert_eq!(
            (t.date().as_str(), t.hms().as_str(), t.weekday),
            ("2024-02-29", "23:59:59", 3)
        );
        let t = taipei(951_840_000);
        assert_eq!((t.date().as_str(), t.weekday), ("2000-03-01", 2));
        let t = taipei(0);
        assert_eq!(
            (t.date().as_str(), t.hms().as_str()),
            ("1970-01-01", "08:00:00")
        );
    }

    #[test]
    fn test_ac2_the_day_folder_changes_at_taipei_midnight_not_utc_midnight() {
        assert_eq!(taipei(1_796_227_199).date(), "2026-12-02");
        assert_eq!(taipei(1_796_227_200).date(), "2026-12-03");
    }

    #[test]
    fn test_ac2_weekend_is_saturday_and_sunday() {
        assert!(taipei(1_796_431_500).is_weekend()); // 2026-12-05 星期六
        assert!(!taipei(1_796_304_058).is_weekend()); // 星期四
    }

    #[test]
    fn test_ac1_clock_text_parses_with_or_without_seconds() {
        assert_eq!(parse_hms("08:45:00"), Ok(31_500));
        assert_eq!(parse_hms("13:45"), Ok(49_500));
        assert_eq!(hms(31_500), "08:45:00");
        assert_eq!(hm(49_500), "13:45");
        for bad in ["", "8:45", "24:00:00", "08:60", "08:45:00:00", "ab:cd"] {
            assert!(parse_hms(bad).is_err(), "{bad:?} 應該被拒絕");
        }
    }

    #[test]
    fn test_ac3_ages_read_as_plain_words() {
        assert_eq!(age_text(5), "5 秒前");
        assert_eq!(age_text(185), "3 分鐘前");
        assert_eq!(span_text(7_500), "2 小時 5 分");
        assert_eq!(span_text(-3), "0 秒");
    }
}
