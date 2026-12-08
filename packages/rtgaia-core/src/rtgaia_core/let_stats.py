"""質子 LETd 的結構統計（EPTN 共識，Lühr et al., phiRO 2024;33:100692）：LETd 跟劑量一起報 —— 每個結構在劑量門檻以上
的體素裡的 LETd 平均、劑量加權平均、中位數、L2%（接近最大、不被單一雜訊體素撐高）、最大，D·LETd（LET 加權劑量，
Gy·keV/µm）、LETd ≥ 2／4 keV/µm 的體積，以及 LET 體積直方圖（LVH）。

* **劑量門檻**：低劑量區的 LETd 由少數射程末端的慢質子決定、統計雜訊大，臨床也不拿來判讀 —— 只看劑量 ≥ 門檻的體素
  （預設參考最大劑量的 10%，同 LETd 圖；可以改成絕對 Gy）。
* LETd 跟劑量都用三線性取樣到結構的體素中心（同 DVH）；沒有劑量的地方（LETd 是 NaN）不算。
* LETd 本身的定義在結果的 provenance（引擎寫：水中、單位密度、一次 ＋ 二次質子、不限制）。
"""

from __future__ import annotations

from typing import Any

import numpy as np

from .dvh import DvhTarget, sample_dose_for_target

LVH_BINS = 50
LET_LEVELS_KEV_UM = (2.0, 4.0)
"""報 V(LETd ≥ x) 的 LETd（keV/µm）。"""
DEFAULT_DOSE_FRACTION = 0.1
"""預設的劑量門檻：參考最大劑量（第 99.5 百分位）的 10%。"""


def reference_max(dose: np.ndarray) -> float:
    """參考最大劑量：第 99.5 百分位（Monte Carlo 的最大值本身是雜訊撐出來的）。"""
    finite = np.isfinite(dose) & (dose > 0)
    return float(np.percentile(dose[finite], 99.5)) if finite.any() else 0.0


def structure_stats(dose: np.ndarray, letd: np.ndarray, threshold_gy: float) -> dict[str, Any]:
    """一個結構的體素（同樣長度的劑量、LETd；LETd NaN ＝ 沒有劑量）→ 統計。`threshold_gy` 以下的體素不算。"""
    n = int(dose.size)
    ok = np.isfinite(letd) & np.isfinite(dose) & (dose >= threshold_gy) & (dose > 0)
    d, ell = dose[ok].astype(np.float64), letd[ok].astype(np.float64)
    out: dict[str, Any] = {"voxels": n, "voxels_above": int(ok.sum()),
                           "above_fraction": float(ok.sum() / n) if n else 0.0}  # fmt: skip
    if not d.size:
        return {**out, "letd_mean": None, "letd_dose_weighted": None, "letd_median": None, "letd_l2": None,
                "letd_max": None, "dlet_mean": None, "dlet_d2": None,
                "v_letd_pct": {f"{x:g}": None for x in LET_LEVELS_KEV_UM}}  # fmt: skip
    dlet = d * ell
    return {
        **out,
        "letd_mean": float(ell.mean()),
        "letd_dose_weighted": float((dlet.sum()) / d.sum()),
        "letd_median": float(np.median(ell)),
        "letd_l2": float(np.percentile(ell, 98)),
        "letd_max": float(ell.max()),
        "dlet_mean": float(dlet.mean()),
        "dlet_d2": float(np.percentile(dlet, 98)),
        "v_letd_pct": {f"{x:g}": float((ell >= x).mean() * 100.0) for x in LET_LEVELS_KEV_UM},
    }


def lvh(letd_values: np.ndarray, edges: np.ndarray) -> list[float]:
    """累積 LVH：LETd ≥ `edges[b]` 的體積百分比（分母 ＝ 劑量門檻以上、有 LETd 的體素）。"""
    v = np.sort(np.asarray(letd_values, dtype=np.float64))
    if not v.size:
        return [0.0] * len(edges)
    below = np.searchsorted(v, edges, side="left")
    return [round(float(x), 3) for x in (1.0 - below / v.size) * 100.0]


def compute(*, dose: np.ndarray, letd: np.ndarray, grid: Any, to_primary: np.ndarray,
            structures: list[tuple[DvhTarget, str]], threshold_gy: float | None = None) -> dict[str, Any]:  # fmt: skip
    """每個結構（`(DVH 目標, 角色)`）的 LET 統計與 LVH（所有結構共用 LETd 軸）。"""
    ref = reference_max(dose)
    thr = float(threshold_gy) if threshold_gy is not None else DEFAULT_DOSE_FRACTION * ref
    sampled = []
    for t, role in structures:
        dv, inside = sample_dose_for_target(t, np.asarray(dose, dtype=np.float32), grid, to_primary)
        lv, linside = sample_dose_for_target(t, np.asarray(letd, dtype=np.float32), grid, to_primary)
        lv = np.where(linside, lv, np.nan)
        dv = np.where(inside, dv, np.nan)
        sampled.append((t, role, dv, lv))
    finite = [lv[np.isfinite(lv) & np.isfinite(dv) & (dv >= thr) & (dv > 0)] for _t, _r, dv, lv in sampled]
    top = max([float(x.max()) for x in finite if x.size] or [1.0])
    edges = np.linspace(0.0, max(top, 1.0), LVH_BINS + 1)
    rows = []
    for (t, role, dv, lv), vals in zip(sampled, finite, strict=True):
        rows.append({"structure_id": t.structure_id, "name": t.name, "role": role, "color_rgb": list(t.color_rgb),
                     **structure_stats(dv, lv, thr), "lvh_pct": lvh(vals, edges)})  # fmt: skip
    return {
        "format_version": 1,
        "dose_threshold_gy": round(thr, 4),
        "dose_threshold_kind": "absolute" if threshold_gy is not None else "fraction_of_max",
        "dose_threshold_fraction": None if threshold_gy is not None else DEFAULT_DOSE_FRACTION,
        "reference_max_gy": round(ref, 4),
        "let_levels_kev_um": list(LET_LEVELS_KEV_UM),
        "lvh_edges_kev_um": [round(float(e), 4) for e in edges],
        "structures": rows,
    }
