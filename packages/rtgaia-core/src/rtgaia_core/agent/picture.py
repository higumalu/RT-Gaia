"""給外部 agent 看的圖（伺服器端畫；跟介面裡副駕駛看的同一種）：

- **刻度圖**：一張切片，四邊加 0–1000 的刻度（刻度外框不算進 0–1000），結構畫輪廓（正在畫的那個粗、其他細），
  先前點過的位置畫上去（綠圈＝加入、紅叉＝排除、黃框＝框選、灰＝退回了的）。模型回 0–1000 的座標，換回體素。
  放大的圖只畫其中一段，刻度照整張的 0–1000 標（`with_ruler` 的 `x_range`／`y_range`）。
- **總覽**：好幾張軸向切片排成一張、每張標上切片號碼（找切片用）。

只用 numpy＋scikit-image：字只有數字、少數大寫字母與符號（內建點陣字），PNG 用 zlib 自己包。
"""

from __future__ import annotations

import struct
import zlib
from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np

RULER_MARGIN = 52
"""刻度外框的寬度（像素）。"""

#: 3×5 點陣字（放大用）：數字與標籤會用到的幾個符號
_GLYPHS: dict[str, tuple[str, ...]] = {
    "0": ("111", "101", "101", "101", "111"),
    "1": ("010", "110", "010", "010", "111"),
    "2": ("111", "001", "111", "100", "111"),
    "3": ("111", "001", "111", "001", "111"),
    "4": ("101", "101", "111", "001", "001"),
    "5": ("111", "100", "111", "001", "111"),
    "6": ("111", "100", "111", "101", "111"),
    "7": ("111", "001", "010", "010", "010"),
    "8": ("111", "101", "111", "101", "111"),
    "9": ("111", "101", "111", "001", "111"),
    "#": ("101", "111", "101", "111", "101"),
    "-": ("000", "000", "111", "000", "000"),
    " ": ("000", "000", "000", "000", "000"),
    # 方向與切面名稱（AX／COR／SAG、R／L／A／P／S／I）
    "A": ("010", "101", "111", "101", "101"),
    "C": ("111", "100", "100", "100", "111"),
    "G": ("111", "100", "101", "101", "111"),
    "I": ("111", "010", "010", "010", "111"),
    "L": ("100", "100", "100", "100", "111"),
    "O": ("111", "101", "101", "101", "111"),
    "P": ("111", "101", "111", "100", "100"),
    "R": ("110", "101", "110", "101", "101"),
    "S": ("111", "100", "111", "001", "111"),
    "X": ("101", "101", "010", "101", "101"),
}

INCLUDE = (60, 255, 90)
EXCLUDE = (255, 60, 60)
BOX = (255, 210, 60)
TARGET = (255, 255, 0)
UNDONE = (150, 150, 150)
CROSS = (0, 220, 255)

WINDOWS: dict[str, tuple[float, float]] = {
    "soft": (40.0, 400.0),
    "lung": (-600.0, 1500.0),
    "bone": (300.0, 1500.0),
    "brain": (40.0, 80.0),
}
"""（中心, 寬度）。"""


@dataclass(frozen=True)
class Mark:
    """先前的提示（刻度座標 0–1000）。"""

    x: float
    y: float
    kind: str
    """include｜exclude｜box｜lasso｜scribble"""
    label: str = ""
    x2: float | None = None
    y2: float | None = None
    undone: bool = False
    """退回了的提示：照原本的形狀畫成灰色（agent 才知道那裡試過）。"""
    positive: bool = True
    """框、套索、塗抹：加入（黃）或排除（紅）。"""
    points: tuple[tuple[float, float], ...] = ()
    """套索、塗抹的路徑（刻度座標）。"""


def windowed(slice2d: np.ndarray, center: float, width: float) -> np.ndarray:
    lo = center - width / 2.0
    out = (np.asarray(slice2d, dtype=np.float32) - lo) / max(width, 1e-6)
    return (np.clip(out, 0.0, 1.0) * 255.0 + 0.5).astype(np.uint8)


def gray_rgb(gray: np.ndarray) -> np.ndarray:
    return np.repeat(gray[:, :, None], 3, axis=2)


def resized(img: np.ndarray, height: int, width: int, *, order: int = 1) -> np.ndarray:
    from skimage.transform import resize

    if img.shape[0] == height and img.shape[1] == width:
        return img
    out = resize(img, (height, width) + img.shape[2:], order=order, preserve_range=True, anti_aliasing=order > 0)
    return out.astype(img.dtype)


def display_size(rows: int, cols: int, row_mm: float, col_mm: float, max_side: int) -> tuple[int, int]:
    """照實際尺寸（體素不一定是正方形）、長邊不超過 `max_side`。"""
    h_mm, w_mm = rows * row_mm, cols * col_mm
    scale = max_side / max(h_mm, w_mm, 1e-6)
    return max(1, round(h_mm * scale)), max(1, round(w_mm * scale))


def outline(mask2d: np.ndarray) -> np.ndarray:
    """mask 的邊界（自己在、四鄰有一個不在）。"""
    m = np.asarray(mask2d, dtype=bool)
    if not m.any():
        return m
    p = np.pad(m, 1)
    inner = p[:-2, 1:-1] & p[2:, 1:-1] & p[1:-1, :-2] & p[1:-1, 2:]
    return m & ~inner


def paint(rgb: np.ndarray, where: np.ndarray, color: Sequence[int], *, thick: int = 1) -> None:
    if thick > 1:
        from scipy.ndimage import binary_dilation

        where = binary_dilation(where, iterations=thick - 1)
    rgb[where] = color


def _pixel(rgb: np.ndarray, rr: np.ndarray, cc: np.ndarray, color: Sequence[int]) -> None:
    ok = (rr >= 0) & (rr < rgb.shape[0]) & (cc >= 0) & (cc < rgb.shape[1])
    rgb[rr[ok], cc[ok]] = color


def line(rgb: np.ndarray, r0: float, c0: float, r1: float, c1: float, color: Sequence[int], *, thick: int = 1) -> None:
    from skimage.draw import line as sk_line

    for d in range(-(thick // 2), thick - thick // 2):
        rr, cc = sk_line(int(round(r0)), int(round(c0)), int(round(r1)), int(round(c1)))
        if abs(r1 - r0) >= abs(c1 - c0):
            _pixel(rgb, rr, cc + d, color)
        else:
            _pixel(rgb, rr + d, cc, color)


def circle(rgb: np.ndarray, r: float, c: float, radius: int, color: Sequence[int], *, thick: int = 3) -> None:
    from skimage.draw import circle_perimeter

    for k in range(thick):
        rr, cc = circle_perimeter(int(round(r)), int(round(c)), max(1, radius - k))
        _pixel(rgb, rr, cc, color)


def rect(rgb: np.ndarray, r0: float, c0: float, r1: float, c1: float, color: Sequence[int], *, thick: int = 3) -> None:
    for a, b, p, q in ((r0, c0, r0, c1), (r1, c0, r1, c1), (r0, c0, r1, c0), (r0, c1, r1, c1)):
        line(rgb, a, b, p, q, color, thick=thick)


def text(rgb: np.ndarray, row: int, col: int, s: str, color: Sequence[int], *, scale: int = 3) -> None:
    """左上角在 (row, col)；每個字 3×5 格、間隔一格。"""
    for n, ch in enumerate(s):
        glyph = _GLYPHS.get(ch)
        if glyph is None:
            continue
        x0 = col + n * 4 * scale
        for gy, bits in enumerate(glyph):
            for gx, bit in enumerate(bits):
                if bit == "1":
                    rgb[
                        max(0, row + gy * scale) : max(0, row + (gy + 1) * scale),
                        max(0, x0 + gx * scale) : max(0, x0 + (gx + 1) * scale),
                    ] = color


def text_width(s: str, *, scale: int = 3) -> int:
    return max(0, len(s) * 4 * scale - scale)


Range = tuple[float, float]
FULL: Range = (0.0, 1000.0)


def ruler_to_pixel(
    x: float, y: float, height: int, width: int, x_range: Range = FULL, y_range: Range = FULL
) -> tuple[float, float]:
    """刻度座標 → 影像那一塊的像素（列, 行）；放大的圖只畫 `x_range`×`y_range` 那一段。"""
    return (
        (y - y_range[0]) / max(y_range[1] - y_range[0], 1e-6) * height,
        (x - x_range[0]) / max(x_range[1] - x_range[0], 1e-6) * width,
    )


def ruler_to_ij(x: float, y: float, rows: int, cols: int) -> tuple[int, int]:
    """刻度座標 → 切片的體素（列 j, 行 i），夾在範圍內。"""
    j = int(np.clip(np.floor(y / 1000.0 * rows), 0, rows - 1))
    i = int(np.clip(np.floor(x / 1000.0 * cols), 0, cols - 1))
    return j, i


def draw_marks(rgb: np.ndarray, marks: Sequence[Mark], x_range: Range = FULL, y_range: Range = FULL) -> None:
    h, w = rgb.shape[:2]
    radius = max(7, round(min(h, w) / 70))
    for m in marks:
        r, c = ruler_to_pixel(m.x, m.y, h, w, x_range, y_range)
        if m.kind == "exclude":
            color = UNDONE if m.undone else EXCLUDE
            line(rgb, r - radius, c - radius, r + radius, c + radius, color, thick=3)
            line(rgb, r - radius, c + radius, r + radius, c - radius, color, thick=3)
        elif m.kind == "box" and m.x2 is not None and m.y2 is not None:
            color = UNDONE if m.undone else (BOX if m.positive else EXCLUDE)
            r2, c2 = ruler_to_pixel(m.x2, m.y2, h, w, x_range, y_range)
            rect(rgb, min(r, r2), min(c, c2), max(r, r2), max(c, c2), color, thick=3)
        elif m.kind in ("lasso", "scribble") and len(m.points) >= 2:
            color = UNDONE if m.undone else (BOX if m.positive else EXCLUDE)
            px = [ruler_to_pixel(a, b, h, w, x_range, y_range) for a, b in m.points]
            if m.kind == "lasso":
                px.append(px[0])
            for (ra, ca), (rb, cb) in zip(px, px[1:], strict=False):
                line(rgb, ra, ca, rb, cb, color, thick=3)
        else:
            color = UNDONE if m.undone else INCLUDE
            circle(rgb, r, c, radius, color)
        if m.label:
            text(rgb, int(r - radius - 14), int(c + radius + 3), m.label, color, scale=2)


def crosshair(rgb: np.ndarray, r: float, c: float, *, color: Sequence[int] = CROSS, gap: int = 10) -> None:
    """十字：橫豎兩條線穿過 (r, c)，中間留空（不蓋住落點本身）。"""
    h, w = rgb.shape[:2]
    for a, b in ((0, r - gap), (r + gap, h - 1)):
        if b > a:
            line(rgb, a, c, b, c, color, thick=1)
    for a, b in ((0, c - gap), (c + gap, w - 1)):
        if b > a:
            line(rgb, r, a, r, b, color, thick=1)


def _tick_step(span: float) -> float:
    """大刻度的間隔：整張（1000）每 100；放大的圖每 50／20／10，一邊大約十個數字。"""
    for step in (10.0, 20.0, 50.0):
        if span / step <= 10:
            return step
    return 100.0


def with_ruler(img: np.ndarray, x_range: Range = FULL, y_range: Range = FULL) -> np.ndarray:
    """加白色外框與刻度（整張是 0–1000：每 50 一小刻、每 100 一大刻加數字；放大的圖標它那一段的數字）。"""
    h, w = img.shape[:2]
    m = RULER_MARGIN
    out = np.full((h + 2 * m, w + 2 * m, 3), 255, dtype=np.uint8)
    out[m : m + h, m : m + w] = img
    black = (0, 0, 0)
    for along, (lo, hi) in (("x", x_range), ("y", y_range)):
        major_step = _tick_step(hi - lo)
        minor_step = major_step / 2
        v = np.ceil(lo / minor_step - 1e-9) * minor_step
        while v <= hi + 1e-9:
            major = abs(v / major_step - round(v / major_step)) < 1e-6
            n = 12 if major else 6
            t = 2 if major else 1
            label = str(int(round(v)))
            tw = text_width(label, scale=2)
            if along == "x":
                x = m + (v - lo) / max(hi - lo, 1e-6) * w
                line(out, m - n, x, m - 1, x, black, thick=t)
                line(out, m + h, x, m + h + n - 1, x, black, thick=t)
                if major:
                    text(out, 6, int(x - tw / 2), label, black, scale=2)
                    text(out, m + h + 18, int(x - tw / 2), label, black, scale=2)
            else:
                y = m + (v - lo) / max(hi - lo, 1e-6) * h
                line(out, y, m - n, y, m - 1, black, thick=t)
                line(out, y, m + w, y, m + w + n - 1, black, thick=t)
                if major:
                    text(out, int(y - 5), m - 16 - tw, label, black, scale=2)
                    text(out, int(y - 5), m + w + 16, label, black, scale=2)
            v += minor_step
    return out


def side_by_side(panels: Sequence[tuple[np.ndarray, str]], *, gap: int = 12) -> np.ndarray:
    """好幾張圖並排（上面各一行標題），高度不同的補白。"""
    head = 34
    height = max(p.shape[0] for p, _ in panels) + head
    width = sum(p.shape[1] for p, _ in panels) + gap * (len(panels) - 1)
    out = np.full((height, width, 3), 255, dtype=np.uint8)
    x = 0
    for img, label in panels:
        out[head : head + img.shape[0], x : x + img.shape[1]] = img
        text(out, 6, x + RULER_MARGIN, label, (0, 0, 0), scale=4)
        x += img.shape[1] + gap
    return out


def mosaic(tiles: Sequence[tuple[np.ndarray, str]], cols: int, tile_width: int = 300) -> np.ndarray:
    """好幾張切片排成一張（每張左上角標文字），寬 `cols` 張。"""
    if not tiles:
        return np.full((40, tile_width, 3), 255, dtype=np.uint8)
    first = tiles[0][0]
    th = max(1, round(tile_width * first.shape[0] / max(1, first.shape[1])))
    rows = max(1, -(-len(tiles) // cols))
    head = 30
    out = np.full((rows * (th + head), cols * tile_width, 3), 255, dtype=np.uint8)
    for n, (img, label) in enumerate(tiles):
        x = (n % cols) * tile_width
        y = (n // cols) * (th + head)
        out[y + head : y + head + th, x + 2 : x + tile_width - 2] = resized(img, th, tile_width - 4)
        text(out, y + 6, x + 8, label, (0, 0, 0), scale=3)
    return out


def png(rgb: np.ndarray) -> bytes:
    """RGB uint8 → PNG（不壓縮濾波，zlib 6）。"""
    a = np.ascontiguousarray(rgb, dtype=np.uint8)
    h, w = a.shape[:2]
    raw = np.zeros((h, 1 + w * 3), dtype=np.uint8)
    raw[:, 1:] = a.reshape(h, w * 3)

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    head = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", head)
        + chunk(b"IDAT", zlib.compress(raw.tobytes(), 6))
        + chunk(b"IEND", b"")
    )
