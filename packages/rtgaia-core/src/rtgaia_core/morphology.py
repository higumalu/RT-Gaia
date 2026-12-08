"""結構的外擴、內縮、開運算、閉運算：用 FFT 卷積做（`scipy.signal.fftconvolve`）。

傳統的形態學（逐點掃結構元素）時間跟結構元素的體素數成正比：2 cm 外擴在 1 mm 體素上是約 3 萬個體素的球，
整個身體做下去會卡很久。卷積換成 FFT 後時間只跟網格大小有關（N log N），大 kernel 也一樣快。

* 外擴（dilation）：`mask ⊛ K ≥ 0.5` —— 結構元素裡任一個偏移碰得到結構就算。
* 內縮（erosion）：`mask ⊛ K 翻轉 ≥ |K| − 0.5` —— 結構元素整個放得進結構才留下。
* 結構元素是以 mm 為單位的橢球，六個方向（病人的右、左、前、後、頭、腳）可以各自不同（每個象限各用自己的半軸）；
  0 mm 的方向不長也不縮。體素大小不同的軸（1 × 1 × 3 mm）照 mm 換算，所以非等向資料也對。
* 卷積是整數相加，用 float64 算（誤差遠小於 0.5），閾值不會因為浮點誤差翻掉。float32 在 512 × 512 × 99、4 cm 時
  誤差已到 0.08，更大的邊距、更細的體素會碰到 0.5。
* 對照：SimpleITK 的 `BinaryDilate` 不是逐點卷積（只走邊界），整個身體 4 cm 的球 2.8 s，跟這裡多核心的 2.3 s 差不多；
  但它的球半徑只能是整數個體素、而且三個軸對稱，做不出六個方向各自不同的邊距。
* 網格邊上的結構（例：外輪廓碰到掃描的頭腳兩端）往外照邊上那一片延伸，內縮不會把碰到邊的那幾片吃掉。
* 外擴、內縮的半軸每個方向多加 1/4 個體素（`SUBVOXEL`）：體素化的結構，真正的表面平均在邊上那排體素中心外面一點，
  只量中心到中心會系統性地長太少（縮太少）。量過（球、1.5 × 1.5 × 3 mm）：GTV 半徑 20 外擴 10 mm 對畫成半徑 30 的球，
  不補少 4.6%、補 1/4 格 −0.9%；半徑 10 外擴 5 mm 從 −12.5% 到 −3.2%；內縮同樣從 +5～17% 到 ±1–3%。
  補半格會反過來多 5–12%。

mask 是 `(k, j, i)`；`spacing` 是 `(i, j, k)`；`direction` 是 3×3 列優先（第 r 行 ＝ 體素軸 r 在 LPS 的方向）。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

import numpy as np

#: 六個方向（病人座標）；外擴、內縮的參數名稱照這個
DIRECTIONS: tuple[str, ...] = ("right", "left", "anterior", "posterior", "superior", "inferior")
MAX_MARGIN_MM = 100.0
"""外擴、內縮、開閉的半徑上限（mm；錯誤訊息裡寫死同一個數字）。"""

SUBVOXEL = 0.25
"""外擴、內縮每個方向多加幾個體素（見模組說明）。"""

# LPS 的 +x ＝ 左、+y ＝ 後、+z ＝ 頭；(正方向, 反方向)
_LPS = (("left", "right"), ("posterior", "anterior"), ("superior", "inferior"))


def axis_margins(margins: Mapping[str, float], direction: Sequence[float]) -> list[tuple[float, float]]:
    """六個方向的 mm → 每個體素軸 (i, j, k) 的 (+索引方向的 mm, −索引方向的 mm)。斜的影像取最接近的病人軸。"""
    out: list[tuple[float, float]] = []
    for r in range(3):
        col = [float(direction[a * 3 + r]) for a in range(3)]
        a = int(np.argmax(np.abs(col)))
        pos, neg = _LPS[a]
        if col[a] < 0:
            pos, neg = neg, pos
        out.append((float(margins.get(pos, 0.0)), float(margins.get(neg, 0.0))))
    return out


def ellipsoid(axis_mm: Sequence[tuple[float, float]], spacing: Sequence[float]) -> np.ndarray:
    """結構元素 `(k, j, i)`，中心在正中間（每軸奇數長）；`axis_mm` 是每個體素軸 (i, j, k) 的 (+, −) 半軸 mm。"""
    reach = [
        (int(np.floor(p / float(spacing[r]) + 1e-6)), int(np.floor(n / float(spacing[r]) + 1e-6)))
        for r, (p, n) in enumerate(axis_mm)
    ]
    half = [max(p, n) for p, n in reach]
    grids = np.meshgrid(*[np.arange(-h, h + 1) for h in (half[2], half[1], half[0])], indexing="ij")
    total = np.zeros(grids[0].shape, dtype=np.float64)
    inside = np.ones(grids[0].shape, dtype=bool)
    for d, r in enumerate((2, 1, 0)):
        off = grids[d].astype(np.float64) * float(spacing[r])
        p, n = axis_mm[r]
        semi = np.where(off >= 0, p, n)
        zero = semi <= 0
        # 0 mm 的那一邊：只有偏移 0 可以
        inside &= ~(zero & (off != 0))
        total += np.where(zero, 0.0, (off / np.where(zero, 1.0, semi)) ** 2)
    return (inside & (total <= 1.0 + 1e-9)).astype(np.float64)


def _conv(mask: np.ndarray, kernel: np.ndarray) -> np.ndarray:
    import scipy.fft
    from scipy.signal import fftconvolve

    half = [s // 2 for s in kernel.shape]
    # 邊上照邊上那一片延伸（見模組說明）；卷積後裁回原大小
    padded = np.pad(mask.astype(np.float64), [(h, h) for h in half], mode="edge")
    # FFT 用所有核心（整個身體 4 cm 的卷積：單核 5.8 s → 2.3 s）；float32 快一倍但大 kernel 的誤差會逼近 0.5，不用
    with scipy.fft.set_workers(-1):
        out = fftconvolve(padded, kernel, mode="same")
    return out[tuple(slice(h, h + s) for h, s in zip(half, mask.shape, strict=True))]


def dilate(mask: np.ndarray, kernel: np.ndarray) -> np.ndarray:
    m = np.asarray(mask) > 0
    if kernel.sum() <= 1 or not m.any():
        return m.astype(np.uint8)
    return (_conv(m, kernel) >= 0.5).astype(np.uint8)


def erode(mask: np.ndarray, kernel: np.ndarray) -> np.ndarray:
    m = np.asarray(mask) > 0
    if kernel.sum() <= 1 or not m.any():
        return m.astype(np.uint8)
    return (_conv(m, kernel[::-1, ::-1, ::-1]) >= kernel.sum() - 0.5).astype(np.uint8)


def margins_from(params: Mapping[str, object], base: str = "margin_mm", default: float = 0.0) -> dict[str, float]:
    """`base`（各方向一樣，例 `margin_mm`、`radius_mm`）＋六個方向各自的 `<方向>_mm`（給了就蓋過）→ 六個方向的 mm。"""
    raw = params.get(base)
    every = default if raw is None or raw == "" else float(raw)  # type: ignore[arg-type]
    out: dict[str, float] = {}
    for d in DIRECTIONS:
        v = params.get(f"{d}_mm")
        out[d] = every if v is None or v == "" else float(v)  # type: ignore[arg-type]
        if not 0.0 <= out[d] <= MAX_MARGIN_MM:
            raise ValueError("外擴／內縮要在 0–100 mm")
    return out


def margin(
    mask: np.ndarray,
    spacing: Sequence[float],
    direction: Sequence[float],
    margins: Mapping[str, float],
    *,
    shrink: bool = False,
) -> np.ndarray:
    """外擴（或內縮）六個方向各自的 mm（每個方向多補 `SUBVOXEL` 個體素；0 mm 的方向不補）。"""
    axes = [
        (p + SUBVOXEL * float(spacing[r]) if p > 0 else 0.0, n + SUBVOXEL * float(spacing[r]) if n > 0 else 0.0)
        for r, (p, n) in enumerate(axis_margins(margins, direction))
    ]
    kernel = ellipsoid(axes, spacing)
    return erode(mask, kernel) if shrink else dilate(mask, kernel)


def open_close(
    mask: np.ndarray,
    spacing: Sequence[float],
    direction: Sequence[float],
    radii: Mapping[str, float],
    *,
    close: bool,
) -> np.ndarray:
    """開運算（先縮再擴：去掉比球細的突出、細連結與小塊）或閉運算（先擴再縮：補起比球窄的縫與凹口）。

    球的六個方向（`radii`，病人的右左前後頭腳）可以各自不同；0 的方向不做（例：只在切面上做，頭腳設 0）。
    """
    if not any(v > 0 for v in radii.values()):
        raise ValueError("半徑要在 0–100 mm")
    kernel = ellipsoid(axis_margins(radii, direction), spacing)
    if close:
        return erode(dilate(mask, kernel), kernel)
    return dilate(erode(mask, kernel), kernel)
