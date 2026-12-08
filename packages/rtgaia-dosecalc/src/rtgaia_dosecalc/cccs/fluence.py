"""CCCS 的入射通量圖：等中心平面（射束限制裝置座標 x、y，mm；跟 DICOM 的 jaw／葉片位置同定義）上每單位立體角的
相對強度。跟 GPU Monte Carlo 的射源模型（`engines.topas.source_plan`）用同一組參數：

* **每個準直器一張穿透圖**：開的地方 1、擋住的地方 ＝ 鎢的穿透 Σ_E w_E·exp(−μ_W(E)·密度比·厚度)（w_E 是能量通量的權重；
  跟 Monte Carlo 的準直器同一個鎢衰減）。MLC 的開口兩側各放大 DLG／2（跟 GPU 引擎一樣）。
* **原射源**：每張圖用焦點投影到等中心平面的高斯模糊 σ·(SAD − z)／z（z ＝ 準直器中間的高度）再相乘；乘離軸的強度
  （FFF 的高斯角分佈、徑向通量）÷ 參考射野裡的平均（跟 Monte Carlo 的「每個歷史」換算一致）。
* **機頭散射**（extra-focal）：同樣的開口用延伸射源的模糊 σ_ef·(SAD − z)／(z − d_ef)，在 4 mm 的粗網格上做再內插回來。
* 兩個成分照射源模型的比例相加（電子污染不在 CCCS 裡：它只影響建成區，最後由 Monte Carlo 修正）。
* 監測游離腔的反散射：每 MU 的強度 ÷ s（同 `topas.backscatter_factor`）。

不模擬：葉片之間的漏射與 tongue-and-groove、圓弧葉端（用 DLG 代替）、離軸能譜軟化。
"""

from __future__ import annotations

import dataclasses
import math
from dataclasses import dataclass
from typing import Any

import numpy as np
from scipy.ndimage import gaussian_filter, map_coordinates

from .. import wedge_filter
from ..delivery import Beam, ControlPoint, wedge_in

PIXEL_MM = 1.0
COARSE_MM = 4.0
REFERENCE_HALF_MM = 200.0
MAX_HALF_MM = 300.0


@dataclass
class FluenceMap:
    values: np.ndarray
    """(ny, nx) float32；`values[j, i]` 在 (x0 + i·d, y0 + j·d)。"""
    x0: float
    y0: float
    d: float


def tungsten_transmission(tb: Any, energies: np.ndarray, weights: np.ndarray, path_mm: float) -> float:
    """Σ_E w_E e^{−μ_W(E)·ℓ}，w_E ∝ 光子數 × 能量。ℓ 已乘密度比。"""
    e = np.asarray(energies, dtype=np.float64)
    w = np.asarray(weights, dtype=np.float64) * e
    mu = np.interp(np.log(e), np.log(tb.energies), tb.mu_tungsten)
    return float((w * np.exp(-mu * path_mm)).sum() / w.sum())


def _height(spec: dict[str, Any]) -> float:
    return float(spec["source_to_upstream_mm"]) + float(spec["thickness_mm"]) / 2


def _cover(c: np.ndarray, lo: Any, hi: Any, d: float) -> np.ndarray:
    """像素（中心 c、寬 d）被開口 [lo, hi] 蓋住的比例 0–1：邊緣不量化到像素格（量化的話 5.58 mm 的葉片邊緣會被當成
    6.0，往外 0.4 mm，1 cm 的 MLC 射野輸出高 3–4%）。"""
    return np.clip((np.minimum(hi, c + d / 2) - np.maximum(lo, c - d / 2)) / d, 0.0, 1.0)


def _devices(
    beam: Beam, cp: ControlPoint, model: dict[str, Any], d: float = PIXEL_MM
) -> list[tuple[str, dict[str, Any], Any]]:  # fmt: skip
    """(名稱, 規格, 開口函式 f(X, Y) → 被開口蓋住的比例 0–1)；X、Y 是寬 `d` 的像素中心。"""
    col = model["params"]["collimators"]
    out: list[tuple[str, dict[str, Any], Any]] = []
    for key, axis in (("fixed_x", 0), ("fixed_y", 1)):
        if key in col:
            h = float(col[key]["half_field_mm"])
            out.append((key, col[key], (lambda X, Y, h=h, a=axis: _cover(X if a == 0 else Y, -h, h, d))))
    if "jaw_x" in col:
        x1, x2 = cp.jaw_x
        out.append(("jaw_x", col["jaw_x"], lambda X, Y, x1=x1, x2=x2: _cover(X, x1, x2, d)))
    if "jaw_y" in col:
        y1, y2 = cp.jaw_y
        out.append(("jaw_y", col["jaw_y"], lambda X, Y, y1=y1, y2=y2: _cover(Y, y1, y2, d)))
    names = beam.mlc_devices or (["MLCX"] if beam.leaf_boundaries_mm else [])
    for bounds, a_, b_, name in (
        (beam.leaf_boundaries_mm, cp.mlc_a, cp.mlc_b, names[0] if names else None),
        (beam.leaf2_boundaries_mm, cp.mlc2_a, cp.mlc2_b, "MLCX2"),
    ):
        if not bounds or a_ is None or b_ is None or name is None or name not in col:
            continue
        spec = col[name]
        half_dlg = 0.0 if spec.get("leaf_end") == "rounded" else float(spec.get("dlg_mm") or 0.0) / 2
        bb = np.asarray(bounds, dtype=np.float64)
        lo = np.minimum(np.asarray(a_), np.asarray(b_)) - half_dlg
        hi = np.maximum(np.asarray(a_), np.asarray(b_)) + half_dlg

        def mlc_open(
            X: np.ndarray, Y: np.ndarray, bb: np.ndarray = bb, lo: np.ndarray = lo, hi: np.ndarray = hi
        ) -> np.ndarray:
            # 網格是 meshgrid：同一列的 y 一樣 → 每一列查一次葉片排
            row = np.searchsorted(bb, Y[:, 0], side="right") - 1
            inside = ((row >= 0) & (row < len(lo)))[:, None]
            rc = np.clip(row, 0, len(lo) - 1)
            # 葉片排之外（沒有葉片的地方）不擋
            return np.where(inside, _cover(X, lo[rc][:, None], hi[rc][:, None], d), 1.0)

        out.append((name, spec, mlc_open))
    return out


def offaxis(model: dict[str, Any], r_mm: np.ndarray, sad: float) -> np.ndarray:
    """原射源的離軸強度（每單位立體角）：FFF 的高斯角分佈（Marsaglia 座標）× 徑向通量。"""
    p = model["params"]
    out = np.ones_like(r_mm, dtype=np.float64)
    sig = p.get("angular_sigma_deg")
    if sig:
        m = np.sin(np.arctan(r_mm / sad) / 2)
        s = math.sin(math.radians(float(sig)) / 2)
        out = out * np.exp(-(m * m) / (2 * s * s))
    rf = p.get("radial_fluence")
    if rf:
        r = np.asarray(rf["r_mm"], dtype=np.float64)
        w = np.clip(np.asarray(rf["weight"], dtype=np.float64), 0.0, None)
        if len(r) >= 2 and w.max() > 0:
            out = out * np.interp(r_mm, r, w / w.max())
    return out


def reference_mean(model: dict[str, Any], sad: float) -> float:
    """離軸強度在參考射野（等中心平面 ±200 mm 的方形）裡的平均 —— 每 MU 的強度跟 Monte Carlo 一樣換算到參考錐角。"""
    g = np.linspace(-REFERENCE_HALF_MM, REFERENCE_HALF_MM, 161)
    X, Y = np.meshgrid(g, g)
    return float(offaxis(model, np.hypot(X, Y), sad).mean()) or 1.0


def device_transmissions(model: dict[str, Any], tb: Any) -> dict[str, float]:
    p = model["params"]
    e, w = np.asarray(p["spectrum_mev"]), np.asarray(p["spectrum_weights"])
    return {
        name: tungsten_transmission(tb, e, w, float(spec["thickness_mm"]) * float(spec.get("density_factor") or 1.0))
        for name, spec in p["collimators"].items()
    }


def extent(beam: Beam, cp: ControlPoint) -> tuple[float, float, float, float]:
    """會透光的範圍（jaw ∩ 有開的葉片）；沒有 jaw 的機型用 MLC 的開口。"""
    x1, x2 = cp.jaw_x
    y1, y2 = cp.jaw_y
    return x1, x2, y1, y2


def fluence_map(
    beam: Beam, cp: ControlPoint, model: dict[str, Any], transmissions: dict[str, float], *, ref_mean: float,
    margin_mm: float | None = None, pixel_mm: float = PIXEL_MM,
) -> FluenceMap:  # fmt: skip
    """一個控制點狀態的通量圖（每 MU、反散射前）。範圍 ＝ jaw 開口 ＋ 機頭散射模糊的 3σ（最多 ±300 mm）。"""
    return fluence_map_group(beam, [(cp, 1.0)], model, transmissions, ref_mean=ref_mean, margin_mm=margin_mm,
                             pixel_mm=pixel_mm)  # fmt: skip


def fluence_map_group(
    beam: Beam, states: list[tuple[ControlPoint, float]], model: dict[str, Any], transmissions: dict[str, float], *,
    ref_mean: float, margin_mm: float | None = None, pixel_mm: float = PIXEL_MM,
) -> FluenceMap:  # fmt: skip
    """同一個角度的好幾個狀態 [(控制點, 權重)] → 權重相加的通量圖（每個狀態跟單一個的算法一樣）。範圍 ＝ 所有狀態
    開口的聯集。step-and-shoot 的開口、sliding window 的幾百個控制點：不變的部分（離軸強度、主準直器與沒動的 jaw
    的模糊）只算一次；機頭散射對開口是線性的，先加總再做粗網格與模糊。"""
    p = model["params"]
    sad = float(beam.sad_mm)
    ef = p.get("extra_focal") or {}
    ef_frac = float(ef.get("fraction") or 0.0)
    ec_frac = float((p.get("electron_contamination") or {}).get("fraction") or 0.0)
    d_ef = float(ef.get("distance_below_target_mm") or 0.0)
    sig_f = float(p.get("focal_spot_sigma_mm") or 0.0)
    sig_ef = float(ef.get("sigma_mm") or 0.0)
    devs0 = _devices(beam, states[0][0], model, pixel_mm)
    blur_ef = max((sig_ef * (sad - _height(s)) / max(_height(s) - d_ef, 1.0) for _n, s, _f in devs0), default=0.0)
    if margin_mm is None:
        margin_mm = max(20.0, 3.0 * blur_ef if ef_frac > 0 else 20.0)
    ext = np.array([extent(beam, cp) for cp, _w in states])
    x1, x2, y1, y2 = float(ext[:, 0].min()), float(ext[:, 1].max()), float(ext[:, 2].min()), float(ext[:, 3].max())
    lo_x, hi_x = max(-MAX_HALF_MM, x1 - margin_mm), min(MAX_HALF_MM, x2 + margin_mm)
    lo_y, hi_y = max(-MAX_HALF_MM, y1 - margin_mm), min(MAX_HALF_MM, y2 + margin_mm)
    # 粗網格對齊：範圍取 COARSE_MM 的整數倍
    c = COARSE_MM
    lo_x, lo_y = math.floor(lo_x / c) * c, math.floor(lo_y / c) * c
    hi_x, hi_y = math.ceil(hi_x / c) * c, math.ceil(hi_y / c) * c
    xs = np.arange(lo_x + pixel_mm / 2, hi_x, pixel_mm)
    ys = np.arange(lo_y + pixel_mm / 2, hi_y, pixel_mm)
    X, Y = np.meshgrid(xs, ys)
    prim_sum = np.zeros_like(X)
    ef_sum = np.zeros_like(X)
    w_sum = 0.0
    cache: dict[Any, tuple[np.ndarray, np.ndarray]] = {}
    wedge_map: np.ndarray | None = None
    for cp, w in states:
        prim = np.ones_like(X)
        ef_map = np.ones_like(X) if ef_frac > 0 else None
        if wedge_in(beam, cp):
            # 物理楔形板：能譜平均的穿透率（機頭散射也穿過它；楔形板自己的散射與硬化不算）
            if wedge_map is None:
                spec, why = wedge_filter.match(model, beam.wedge or {})
                if spec is None:
                    raise ValueError(why)
                wedge_map = wedge_filter.transmission_map(spec, float((beam.wedge or {}).get("orientation_deg") or 0.0),
                                                          X, Y, p["spectrum_mev"], p["spectrum_weights"], sad)
            prim = prim * wedge_map
            if ef_map is not None:
                ef_map = ef_map * wedge_map
        for name, spec, opened in _devices(beam, cp, model, pixel_mm):
            key = _device_key(name, cp)
            hit = cache.get(key) if key is not None else None
            if hit is None:
                t = transmissions.get(name, 0.0)
                cov = opened(X, Y)
                mask = cov + (1.0 - cov) * t
                z = _height(spec)
                s_f = sig_f * (sad - z) / z / pixel_mm
                hit = (gaussian_filter(mask, s_f, mode="nearest") if s_f > 0.05 else mask, mask)
                if key is not None:
                    cache[key] = hit
            prim *= hit[0]
            if ef_map is not None:
                ef_map *= hit[1]
        prim_sum += w * prim
        if ef_map is not None:
            ef_sum += w * ef_map
        w_sum += w
    out = (1.0 - ef_frac - ec_frac) * prim_sum * offaxis(model, np.hypot(X, Y), sad) / ref_mean
    if ef_frac > 0:
        k = int(round(COARSE_MM / pixel_mm))
        ny, nx = ef_sum.shape
        coarse = ef_sum[: ny - ny % k, : nx - nx % k].reshape(ny // k, k, nx // k, k).mean(axis=(1, 3))
        coarse = gaussian_filter(
            coarse, blur_ef / COARSE_MM, mode="constant", cval=float(min(transmissions.values() or [0.0])) * w_sum
        )
        # 粗網格中心 → 細網格的座標
        fi = (np.arange(nx) + 0.5) / k - 0.5
        fj = (np.arange(ny) + 0.5) / k - 0.5
        FJ, FI = np.meshgrid(fj, fi, indexing="ij")
        fine = map_coordinates(coarse, [FJ.ravel(), FI.ravel()], order=1, mode="nearest").reshape(ny, nx)
        out = out + ef_frac * fine
    return FluenceMap(values=out.astype(np.float32), x0=float(xs[0]), y0=float(ys[0]), d=pixel_mm)


def _device_key(name: str, cp: ControlPoint) -> Any:
    """不隨控制點變的裝置的快取鍵（主準直器、jaw 的位置）；MLC 每個控制點都不一樣 → None（不快取）。"""
    if name.startswith("fixed_"):
        return name
    if name == "jaw_x":
        return (name, tuple(cp.jaw_x))
    if name == "jaw_y":
        return (name, tuple(cp.jaw_y))
    return None


def with_aperture(cp: ControlPoint, **changes: Any) -> ControlPoint:
    return dataclasses.replace(cp, **changes)


def intensity_map(
    beam: Any, cp_like: ControlPoint | None, model: dict[str, Any], intensity: np.ndarray, x_edges: np.ndarray,
    y_edges: np.ndarray, *, ref_mean: float, pixel_mm: float = PIXEL_MM,
) -> FluenceMap:  # fmt: skip
    """理想通量（逆向計畫：子射束權重的格子 `intensity[row, col]`，MU）→ 通量圖：原射源用焦點模糊、乘離軸強度；機頭散射
    用延伸射源模糊。沒有準直器穿透（理想通量）。`cp_like` 沒用到（留給以後的 jaw 限制）。"""
    p = model["params"]
    sad = 1000.0 if beam is None else float(getattr(beam, "sad_mm", 1000.0))
    ef = p.get("extra_focal") or {}
    ef_frac = float(ef.get("fraction") or 0.0)
    ec_frac = float((p.get("electron_contamination") or {}).get("fraction") or 0.0)
    d_ef = float(ef.get("distance_below_target_mm") or 0.0)
    mlc = next((s for name, s in p["collimators"].items() if name.startswith("MLC")), None)
    z = _height(mlc) if mlc else 500.0
    sig_f = float(p.get("focal_spot_sigma_mm") or 0.0) * (sad - z) / z
    blur_ef = float(ef.get("sigma_mm") or 0.0) * (sad - z) / max(z - d_ef, 1.0)
    margin = max(20.0, 3.0 * blur_ef if ef_frac > 0 else 20.0)
    c = COARSE_MM
    lo_x = math.floor((x_edges[0] - margin) / c) * c
    hi_x = math.ceil((x_edges[-1] + margin) / c) * c
    lo_y = math.floor((y_edges[0] - margin) / c) * c
    hi_y = math.ceil((y_edges[-1] + margin) / c) * c
    xs = np.arange(lo_x + pixel_mm / 2, hi_x, pixel_mm)
    ys = np.arange(lo_y + pixel_mm / 2, hi_y, pixel_mm)
    ci = np.searchsorted(x_edges, xs, side="right") - 1
    ri = np.searchsorted(y_edges, ys, side="right") - 1
    okx = (ci >= 0) & (ci < intensity.shape[1])
    oky = (ri >= 0) & (ri < intensity.shape[0])
    pix = np.zeros((len(ys), len(xs)))
    pix[np.ix_(oky, okx)] = intensity[np.ix_(ri[oky], ci[okx])]
    X, Y = np.meshgrid(xs, ys)
    prim = gaussian_filter(pix, sig_f / pixel_mm, mode="constant") if sig_f / pixel_mm > 0.05 else pix
    out = (1.0 - ef_frac - ec_frac) * prim * offaxis(model, np.hypot(X, Y), sad) / ref_mean
    if ef_frac > 0:
        k = int(round(COARSE_MM / pixel_mm))
        ny, nx = pix.shape
        coarse = pix[: ny - ny % k, : nx - nx % k].reshape(ny // k, k, nx // k, k).mean(axis=(1, 3))
        coarse = gaussian_filter(coarse, blur_ef / COARSE_MM, mode="constant")
        fi = (np.arange(nx) + 0.5) / k - 0.5
        fj = (np.arange(ny) + 0.5) / k - 0.5
        FJ, FI = np.meshgrid(fj, fi, indexing="ij")
        out = out + ef_frac * map_coordinates(coarse, [FJ.ravel(), FI.ravel()], order=1, mode="nearest").reshape(ny, nx)
    return FluenceMap(values=out.astype(np.float32), x0=float(xs[0]), y0=float(ys[0]), d=pixel_mm)
