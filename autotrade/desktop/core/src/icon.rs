//! 系統匣的那顆燈（AC9）：一圈淺色的環、中間一顆照顏色畫的圓點（RGBA），不用另外帶圖檔。
//! 環是固定的淺色：工作列是深色的，只畫圓點的話「已收盤」的暗灰色幾乎看不到（2026-12-03 實機看到的）。

use crate::status::Tone;

/// 每種燈的顏色（紅、綠、藍）。跟畫面（`ui/style.css`）用的是同一組。
pub fn tone_rgb(tone: Tone) -> [u8; 3] {
    match tone {
        Tone::Ok => [0x3b, 0x9d, 0xff],      // 運作中：藍
        Tone::Standby => [0x9a, 0xa0, 0xa8], // 待命：灰
        Tone::Warn => [0xff, 0xb0, 0x20],    // 要注意：黃
        Tone::Bad => [0xff, 0x4d, 0x4f],     // 要處理：紅
        Tone::Off => [0x5c, 0x61, 0x6b],     // 收盤／沒有東西：暗灰
    }
}

/// 外面那一圈環的顏色（跟畫面的文字同色）。
pub const RIM_RGB: [u8; 3] = [0xe6, 0xe7, 0xeb];
/// 環的外緣、內緣與中間圓點的半徑，佔邊長的比例（形狀，不是門檻）。
const RIM_OUTER: f32 = 0.46;
const RIM_INNER: f32 = 0.36;
const DOT: f32 = 0.26;

/// 畫一個 `size`×`size` 的圖：淺色的環、中間一顆 `rgb` 顏色的圓點，回傳 RGBA（每個點四個位元組）。邊緣做一點柔邊。
pub fn dot_rgba(size: u32, rgb: [u8; 3]) -> Vec<u8> {
    let mut out = Vec::with_capacity((size * size * 4) as usize);
    let center = (size as f32 - 1.0) / 2.0;
    let side = size as f32;
    for y in 0..size {
        for x in 0..size {
            let (dx, dy) = (x as f32 - center, y as f32 - center);
            let distance = (dx * dx + dy * dy).sqrt();
            let dot = (side * DOT - distance + 0.5).clamp(0.0, 1.0);
            let rim = (side * RIM_OUTER - distance + 0.5).clamp(0.0, 1.0)
                * (distance - side * RIM_INNER + 0.5).clamp(0.0, 1.0);
            let (colour, alpha) = if dot > 0.0 {
                (rgb, dot)
            } else {
                (RIM_RGB, rim)
            };
            out.extend_from_slice(&[
                colour[0],
                colour[1],
                colour[2],
                (alpha * 255.0).round() as u8,
            ]);
        }
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_ac9_dot_in_the_middle_light_ring_around_it_clear_corners() {
        let size = 32;
        let image = dot_rgba(size, tone_rgb(Tone::Bad));
        assert_eq!(image.len(), (size * size * 4) as usize);
        let at = |x: u32, y: u32| {
            let i = ((y * size + x) * 4) as usize;
            [image[i], image[i + 1], image[i + 2], image[i + 3]]
        };
        assert_eq!(at(16, 16), [0xff, 0x4d, 0x4f, 255]);
        assert_eq!(at(0, 0)[3], 0);
        assert_eq!(at(31, 31)[3], 0);
        // 環：正上方離中心約 12.5 點的地方是淺色、不透明；環與圓點之間是透明的
        assert_eq!(at(16, 3), [RIM_RGB[0], RIM_RGB[1], RIM_RGB[2], 255]);
        assert_eq!(at(16, 6)[3], 0);
    }

    #[test]
    fn test_ac9_each_state_has_its_own_colour() {
        let all = [Tone::Ok, Tone::Standby, Tone::Warn, Tone::Bad, Tone::Off];
        for (i, a) in all.iter().enumerate() {
            for b in &all[i + 1..] {
                assert_ne!(tone_rgb(*a), tone_rgb(*b), "{a:?} 與 {b:?} 不能同色");
            }
        }
    }
}
