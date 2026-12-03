"""畫桌面程式的圖示（安裝檔、工作列、開始功能表用的那一個），只用 Python 內建的東西。

    python tools/make_icons.py

產出 `src-tauri/icons/` 底下的四個檔（`tauri.conf.json` 的 `bundle.icon` 列的那四個）。
圖示是深色圓角方塊上一顆橘色的燈；系統匣那顆會變色的燈不在這裡，是程式執行時自己畫的（`core/src/icon.rs`）。
同樣的輸入每次產出一模一樣的檔。
"""

from __future__ import annotations

import struct
import zlib
from pathlib import Path

OUT = Path(__file__).resolve().parent.parent / "src-tauri" / "icons"
BACKGROUND = (0x15, 0x16, 0x1C)  # 跟畫面的卡片同色
ACCENT = (0xFF, 0x7A, 0x00)  # 跟畫面的橘色同色
SUPERSAMPLE = 4  # 每個像素切成 4×4 來算邊緣，圓才不會有鋸齒
CORNER = 0.22  # 圓角半徑佔邊長的比例
RING_OUTER = 0.36  # 外圈、內圈、中心那顆燈的半徑（佔邊長的比例）
RING_INNER = 0.28
DOT = 0.17
PNG_SIZES = {"32x32.png": 32, "128x128.png": 128, "128x128@2x.png": 256}
ICO_SIZES = (16, 24, 32, 48, 64, 256)
ICO_PNG_FROM = 256  # 圖示檔裡只有這麼大的那一層可以用 PNG 壓，其他層要用點陣圖


def _inside_rounded_square(x: float, y: float) -> bool:
    """(x, y) 在 0～1 的方塊裡；回傳是不是落在圓角方塊內。"""
    dx = max(CORNER - x, x - (1 - CORNER), 0.0)
    dy = max(CORNER - y, y - (1 - CORNER), 0.0)
    return dx * dx + dy * dy <= CORNER * CORNER


def _colour_at(x: float, y: float) -> tuple[int, int, int] | None:
    if not _inside_rounded_square(x, y):
        return None
    distance = ((x - 0.5) ** 2 + (y - 0.5) ** 2) ** 0.5
    if distance <= DOT or RING_INNER <= distance <= RING_OUTER:
        return ACCENT
    return BACKGROUND


def render(size: int) -> bytes:
    """畫一張 size×size 的圖，回傳 RGBA 的位元組（由上到下）。"""
    out = bytearray()
    steps = SUPERSAMPLE
    for row in range(size):
        for column in range(size):
            red = green = blue = covered = 0
            for sub_y in range(steps):
                for sub_x in range(steps):
                    colour = _colour_at(
                        (column + (sub_x + 0.5) / steps) / size,
                        (row + (sub_y + 0.5) / steps) / size,
                    )
                    if colour is not None:
                        covered += 1
                        red += colour[0]
                        green += colour[1]
                        blue += colour[2]
            if covered == 0:
                out += b"\x00\x00\x00\x00"
            else:
                alpha = round(255 * covered / (steps * steps))
                out += bytes(
                    (round(red / covered), round(green / covered), round(blue / covered), alpha)
                )
    return bytes(out)


def _chunk(kind: bytes, body: bytes) -> bytes:
    return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))


def png(size: int, rgba: bytes) -> bytes:
    """把 RGBA 包成 PNG。"""
    stride = size * 4
    rows = b"".join(b"\x00" + rgba[at : at + stride] for at in range(0, len(rgba), stride))
    header = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", header)
        + _chunk(b"IDAT", zlib.compress(rows, 9))
        + _chunk(b"IEND", b"")
    )


def _bitmap_layer(size: int, rgba: bytes) -> bytes:
    """圖示檔裡的一層點陣圖：由下到上的 BGRA，後面跟一張全透明判斷用的遮罩。"""
    stride = size * 4
    pixels = bytearray()
    for row in range(size - 1, -1, -1):
        line = rgba[row * stride : (row + 1) * stride]
        for at in range(0, stride, 4):
            pixels += bytes((line[at + 2], line[at + 1], line[at], line[at + 3]))
    mask_stride = ((size + 31) // 32) * 4
    mask = bytearray()
    for row in range(size - 1, -1, -1):
        bits = bytearray(mask_stride)
        for column in range(size):
            if rgba[(row * size + column) * 4 + 3] == 0:
                bits[column // 8] |= 0x80 >> (column % 8)
        mask += bits
    header = struct.pack(
        "<IiiHHIIiiII", 40, size, size * 2, 1, 32, 0, len(pixels) + len(mask), 0, 0, 0, 0
    )
    return header + bytes(pixels) + bytes(mask)


def ico(sizes: tuple[int, ...]) -> bytes:
    """把好幾個大小包成一個 Windows 圖示檔。"""
    layers = []
    for size in sizes:
        rgba = render(size)
        layers.append(png(size, rgba) if size >= ICO_PNG_FROM else _bitmap_layer(size, rgba))
    out = struct.pack("<HHH", 0, 1, len(sizes))
    offset = 6 + 16 * len(sizes)
    for size, layer in zip(sizes, layers, strict=True):
        shown = 0 if size >= 256 else size  # 格式規定：256 寫成 0
        out += struct.pack("<BBBBHHII", shown, shown, 0, 0, 1, 32, len(layer), offset)
        offset += len(layer)
    return out + b"".join(layers)


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    for name, size in PNG_SIZES.items():
        (OUT / name).write_bytes(png(size, render(size)))
    (OUT / "icon.ico").write_bytes(ico(ICO_SIZES))
    for path in sorted(OUT.iterdir()):
        print(f"{path.name}  {path.stat().st_size} bytes")


if __name__ == "__main__":
    main()
