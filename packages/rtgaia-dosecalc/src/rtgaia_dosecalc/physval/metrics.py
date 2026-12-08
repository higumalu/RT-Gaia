"""比對器：從深度劑量、側向分佈、能譜算出判定用的量。全部先用解析資料測過（`test_physval_metrics.py`）。

統計：每個量都盡量附 1σ（從輸入的批次不確定度傳遞），判定用「|差| ≤ 容許 ＋ k·σ合併」，k 預設 3。
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass

import numpy as np


@dataclass(frozen=True)
class Value:
    value: float
    sd: float = 0.0


def _crossing(z: np.ndarray, d: np.ndarray, level: float, start: int) -> tuple[float, int] | None:
    """從 `start`（峰）往深處，第一個 d 由 ≥ level 掉到 < level 的位置（線性內插）。"""
    for i in range(start, len(d) - 1):
        if d[i] >= level > d[i + 1]:
            t = (d[i] - level) / (d[i] - d[i + 1])
            return float(z[i] + t * (z[i + 1] - z[i])), i
    return None


def peak_index(d: np.ndarray, smooth: int = 1) -> int:
    """峰的位置：先做 `2·smooth+1` 點平均再取最大（雜訊不會讓峰跳到平台）。"""
    if smooth > 0 and len(d) > 2 * smooth + 1:
        k = np.ones(2 * smooth + 1) / (2 * smooth + 1)
        return int(np.argmax(np.convolve(d, k, mode="same")))
    return int(np.argmax(d))


def peak_value(d: np.ndarray, sd: np.ndarray | None = None, fit_points: int = 2) -> Value:
    """峰值：最大點附近 ±`fit_points` 點擬合拋物線的頂點（避免取到單點的雜訊高點）。"""
    i = peak_index(d)
    lo, hi = max(0, i - fit_points), min(len(d), i + fit_points + 1)
    x = np.arange(lo, hi, dtype=np.float64)
    y = d[lo:hi]
    if len(x) >= 3:
        a, b, c = np.polyfit(x, y, 2)
        if a < 0:
            xv = -b / (2 * a)
            if lo <= xv <= hi - 1:
                v = float(c - b * b / (4 * a))
                s = float(sd[i]) if sd is not None else 0.0
                return Value(v, s)
    return Value(float(d[i]), float(sd[i]) if sd is not None else 0.0)


def distal_range(z: np.ndarray, d: np.ndarray, fraction: float, sd: np.ndarray | None = None) -> Value:
    """遠端 R_fraction（例如 0.8 → R80）：峰之後劑量降到 fraction × 峰值的深度。σ ≈ 該處劑量的 σ ÷ |斜率|。"""
    peak = peak_value(d, sd)
    level = fraction * peak.value
    hit = _crossing(z, d, level, peak_index(d))
    if hit is None:
        return Value(math.nan, math.nan)
    r, i = hit
    if sd is None:
        return Value(r)
    slope = abs((d[i + 1] - d[i]) / (z[i + 1] - z[i]))
    local = math.hypot(float(sd[i]), float(sd[i + 1])) / 2
    level_sd = fraction * peak.sd
    return Value(r, math.hypot(local, level_sd) / slope if slope > 0 else math.inf)


def distal_falloff(
    z: np.ndarray, d: np.ndarray, sd: np.ndarray | None = None, hi: float = 0.8, lo: float = 0.2
) -> Value:
    a, b = distal_range(z, d, hi, sd), distal_range(z, d, lo, sd)
    return Value(b.value - a.value, math.hypot(a.sd, b.sd))


def peak_to_entrance(
    z: np.ndarray, d: np.ndarray, sd: np.ndarray | None = None, entrance: tuple[float, float] = (2.0, 10.0)
) -> Value:
    """峰值 ÷ 入射區（預設 2–10 mm 深）平均。"""
    sel = (z >= entrance[0]) & (z <= entrance[1])
    if not np.any(sel):
        return Value(math.nan, math.nan)
    ent = float(d[sel].mean())
    ent_sd = float(np.sqrt(np.sum(sd[sel] ** 2)) / sel.sum()) if sd is not None else 0.0
    pk = peak_value(d, sd)
    v = pk.value / ent
    return Value(v, v * math.hypot(pk.sd / pk.value if pk.value else 0.0, ent_sd / ent if ent else 0.0))


@dataclass(frozen=True)
class Pointwise:
    diff: np.ndarray
    """(test − ref) ÷ norm。"""
    sd: np.ndarray
    """合併 1σ ÷ norm。"""
    passed: np.ndarray
    worst: float
    """最差的 |差| − k·σ（≤ 容許就過；報告用）。"""
    mean: float


def pointwise(
    ref: np.ndarray,
    test: np.ndarray,
    ref_sd: np.ndarray,
    test_sd: np.ndarray,
    *,
    norm: float | np.ndarray,
    tol: float,
    mask: np.ndarray | None = None,
    k: float = 3.0,
) -> Pointwise:
    """逐點：|test − ref| ÷ norm ≤ tol ＋ k·σ合併 ÷ norm。
    `norm` 是純量（全域，例如峰值）或陣列（局部，例如參考值本身）；
    `mask` 選要判定的點（norm 為 0 的點要排除）。"""
    with np.errstate(divide="ignore", invalid="ignore"):
        diff = (test - ref) / norm
        sd = np.sqrt(ref_sd**2 + test_sd**2) / norm
    m = np.ones(diff.shape, dtype=bool) if mask is None else mask
    ok = np.abs(diff) <= tol + k * sd
    excess = np.abs(diff) - k * sd
    return Pointwise(diff=diff, sd=sd, passed=ok | ~m, worst=float(excess[m].max()) if np.any(m) else 0.0,
                     mean=float(diff[m].mean()) if np.any(m) else 0.0)  # fmt: skip


def gamma_1d(
    z: np.ndarray,
    ref: np.ndarray,
    test: np.ndarray,
    *,
    dose_tol: float,
    dta_mm: float,
    norm: float | None = None,
    threshold: float = 0.1,
    oversample: int = 10,
) -> tuple[np.ndarray, float]:
    """1D γ（全域）：每個參考點找 test 曲線上最小的 sqrt((Δz／DTA)² ＋ (ΔD／(dose_tol·norm))²)。
    回 (γ 陣列，參考值 < threshold × norm 的點是 NaN；通過率)。test 線性內插加密 `oversample` 倍。"""
    norm = float(np.max(ref)) if norm is None else norm
    fine = np.linspace(z[0], z[-1], (len(z) - 1) * oversample + 1)
    tf = np.interp(fine, z, test)
    g = np.full(len(z), np.nan)
    for i, (zi, di) in enumerate(zip(z, ref, strict=True)):
        if di < threshold * norm:
            continue
        win = np.abs(fine - zi) <= 3 * dta_mm
        dz = (fine[win] - zi) / dta_mm
        dd = (tf[win] - di) / (dose_tol * norm)
        g[i] = float(np.sqrt(np.min(dz * dz + dd * dd)))
    valid = ~np.isnan(g)
    rate = float(np.mean(g[valid] <= 1.0)) if np.any(valid) else math.nan
    return g, rate


def gaussian_fit(x: np.ndarray, p: np.ndarray, core: float = 0.1) -> tuple[float, float]:
    """核心（≥ core × 峰值的點）的高斯 (μ, σ)：擬合 ln p 的拋物線。尾巴（halo、核反應、單次散射）不影響。"""
    sel = p >= core * float(np.max(p))
    if sel.sum() < 3:
        return math.nan, math.nan
    a, b, _ = np.polyfit(x[sel], np.log(p[sel]), 2)
    if a >= 0:
        return math.nan, math.nan
    return float(-b / (2 * a)), math.sqrt(-1.0 / (2 * a))


def batch_value(values: list[float]) -> Value:
    """每一批各自量出的值 → 平均 ± 平均的標準誤（批數 1 時 σ ＝ 0）。"""
    v = np.asarray([x for x in values if not math.isnan(x)], dtype=np.float64)
    if v.size == 0:
        return Value(math.nan, math.nan)
    sd = float(v.std(ddof=1) / math.sqrt(v.size)) if v.size > 1 else 0.0
    return Value(float(v.mean()), sd)


def jackknife(rows: np.ndarray, fn: Callable[[np.ndarray], float]) -> Value:
    """`rows` ＝ 每一批的直方圖（或任何可以相加的量）。值 ＝ fn(全部加總)；σ ＝ 刪一批的 jackknife。
    每批的量少（幾百個粒子）時，逐批擬合會偏、會吵；刪一批的子樣本仍有 (B−1)/B 的資料。"""
    rows = np.atleast_2d(rows)
    total = rows.sum(axis=0)
    v = fn(total)
    b = rows.shape[0]
    if b < 2:
        return Value(v, 0.0)
    loo = np.array([fn(total - rows[i]) for i in range(b)])
    loo = loo[~np.isnan(loo)]
    if loo.size < 2:
        return Value(v, math.nan)
    return Value(v, float(math.sqrt((loo.size - 1) / loo.size * np.sum((loo - loo.mean()) ** 2))))


def smooth_sd(sd: np.ndarray, half: int = 2) -> np.ndarray:
    """批次法的 σ 本身很吵（20 批 → σ 的相對誤差約 16%）：沿曲線把變異數做 ±half 點的移動平均，等於借鄰點的自由度。"""
    if half <= 0 or sd.size < 2 * half + 1:
        return sd
    k = np.ones(2 * half + 1)
    var = np.convolve(sd**2, k, mode="same") / np.convolve(np.ones_like(sd), k, mode="same")
    return np.sqrt(var)


def gaussian_sigma(x: np.ndarray, p: np.ndarray, sd: np.ndarray | None = None, core: float = 0.1) -> Value:
    """側向分佈核心的高斯 σ：只用 ≥ core × 峰值的點，擬合 ln p 的拋物線（加權）。halo 不影響核心。"""
    pk = float(np.max(p))
    sel = p >= core * pk
    if sel.sum() < 3:
        return Value(math.nan, math.nan)
    xs, ys = x[sel], np.log(p[sel])
    w = None
    if sd is not None:
        rel = np.where(p[sel] > 0, sd[sel] / p[sel], 1.0)
        w = 1.0 / np.maximum(rel, 1e-6)
    coef, cov = np.polyfit(xs, ys, 2, w=w, cov="unscaled") if w is not None else (np.polyfit(xs, ys, 2), None)
    a = coef[0]
    if a >= 0:
        return Value(math.nan, math.nan)
    s = math.sqrt(-1.0 / (2 * a))
    s_sd = 0.0
    if cov is not None:
        a_sd = math.sqrt(max(cov[0][0], 0.0))
        s_sd = 0.5 * s * a_sd / abs(a)
    return Value(s, s_sd)


def outside_fraction(x: np.ndarray, p: np.ndarray, r: float) -> float:
    """|x| > r 的部分佔整條分佈的比例（halo）。"""
    tot = float(p.sum())
    return float(p[np.abs(x) > r].sum()) / tot if tot > 0 else math.nan


def histogram_moments(edges_lo: float, edges_hi: float, h: np.ndarray) -> tuple[float, float, float]:
    """等寬直方圖 → (平均, 標準差, 總數)。"""
    n = len(h)
    c = edges_lo + (np.arange(n) + 0.5) * (edges_hi - edges_lo) / n
    tot = float(h.sum())
    if tot <= 0:
        return math.nan, math.nan, 0.0
    m = float((c * h).sum() / tot)
    v = float(((c - m) ** 2 * h).sum() / tot)
    return m, math.sqrt(v), tot


def histogram_core_sigma(edges_lo: float, edges_hi: float, h: np.ndarray, core: float = 0.1) -> float:
    """直方圖核心的高斯 σ（同 `gaussian_sigma`）：角分佈、位置分佈的單次散射尾巴不進來。"""
    return histogram_core_fit(edges_lo, edges_hi, h, core)[1]


def histogram_core_fit(edges_lo: float, edges_hi: float, h: np.ndarray, core: float = 0.1) -> tuple[float, float]:
    n = len(h)
    c = edges_lo + (np.arange(n) + 0.5) * (edges_hi - edges_lo) / n
    return gaussian_fit(c, h.astype(np.float64), core)
