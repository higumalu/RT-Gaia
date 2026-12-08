"""近接治療 Monte Carlo 在水裡的驗證與 TG-43 參數的萃取（`scripts/brachy-mc-tg43.py`、GPU 測試用）。

* `water_run`：一個停留點在水立方體的中心（軸 ＝ +z），每 U·h 的劑量（Gy）與 1σ。
* `tg43_from_dose`：從 3D 劑量萃取 Λ、g_L(r)、F(r, θ)。體素平均的幾何效應先扣掉：每個體素的
  q ＝ D／〈G_L〉_體素（〈〉是體素裡 4³ 個點的平均）是 (r, θ) 的平滑函數，再照 (r, θ) 分格平均（軸對稱）。
  g_L(r) ＝ q(r, 90°)／q(1 cm, 90°)、F(r, θ) ＝ q(r, θ)／q(r, 90°)、Λ ＝ D(1 cm, 90°)／S_K ＝ q(1, 90°)·G_L(1, 90°)。
* `compare`：MC 的參數對一份 TG-43 資料（例如共識資料）的比值。
"""

from __future__ import annotations

from typing import Any

import numpy as np

from . import tg43
from .sources import TG43Source

SUB = 4
"""體素平均 G_L 的取樣：每軸 4 點。"""


def water_run(xs: Any, model: Any, *, half_mm: float, spacing_mm: float, histories: int, kd2: float,
              seed: int = 11, batches: int = 10) -> tuple[np.ndarray, np.ndarray, float]:  # fmt: skip
    """回 (劑量 Gy／(U·h), 1σ, 網格外緣角)；網格是 (2·half／spacing)³、中心是射源。"""
    from .mc import dose_per_uh

    n = int(round(2 * half_mm / spacing_mm))
    n += 1 - n % 2  # 奇數：射源在一個體素的中心
    water = xs.index("water")
    mat = np.full((n, n, n), water, dtype=np.uint8)
    rho = np.ones((n, n, n), dtype=np.float32)
    corner = -n * spacing_mm / 2
    d, s = dose_per_uh(xs, model, mat=mat, rho=rho, spacing=(spacing_mm,) * 3, corner=(corner,) * 3,
                       positions=np.zeros((1, 3)), axes=np.array([[0.0, 0.0, 1.0]]), weights=np.ones(1),
                       histories=histories, batches=batches, seed=seed, kd2=kd2)  # fmt: skip
    return d, s, corner


def _mean_geometry(x: np.ndarray, y: np.ndarray, z: np.ndarray, sp: float, length_cm: float) -> np.ndarray:
    """體素（中心 x、y、z mm、邊長 sp）裡 G_L 的平均（cm⁻²）。"""
    acc = np.zeros_like(x, dtype=np.float64)
    off = (np.arange(SUB) + 0.5) / SUB - 0.5
    for a in off:
        for b in off:
            for c in off:
                px, py, pz = (x + a * sp) / 10, (y + b * sp) / 10, (z + c * sp) / 10
                rr = np.sqrt(px * px + py * py + pz * pz)
                th = np.degrees(np.arctan2(np.hypot(px, py), pz))
                acc += tg43.geometry(rr, th, length_cm)
    return acc / SUB**3


def tg43_from_dose(dose: np.ndarray, corner: float, spacing_mm: float, length_cm: float, *, r_cm: list[float],
                   theta_deg: list[float], r_bin_mm: float = 1.0, theta_bin_deg: float = 2.0,
                   min_r_cm: float = 0.25) -> dict[str, Any]:  # fmt: skip
    """3D 劑量（每 U·h）→ {lam, r_cm, g_L, theta_deg, F, q}。`r_cm` 要包含 1。θ 的格寬在小角度自動縮小。"""
    n = dose.shape[0]
    c = corner + (np.arange(n) + 0.5) * spacing_mm
    rmax_mm = max(r_cm) * 10 + 2 * spacing_mm
    rs, ths, qs = [], [], []
    yy, xx = np.meshgrid(c, c, indexing="ij")
    for k in range(n):
        z = c[k]
        if abs(z) > rmax_mm:
            continue
        rr = np.sqrt(xx * xx + yy * yy + z * z)
        keep = (rr <= rmax_mm) & (rr >= min_r_cm * 10 - spacing_mm) & np.isfinite(dose[k])
        if not keep.any():
            continue
        x, y = xx[keep], yy[keep]
        qs.append(dose[k][keep] / _mean_geometry(x, y, np.full_like(x, z), spacing_mm, length_cm))
        rs.append(rr[keep] / 10)
        ths.append(np.degrees(np.arctan2(np.hypot(x, y), z)))
    r_all, th_all, q_all = np.concatenate(rs), np.concatenate(ths), np.concatenate(qs)
    q_tab = np.full((len(theta_deg), len(r_cm)), np.nan)
    for j, ri in enumerate(r_cm):
        sel_r = np.abs(r_all - ri) <= r_bin_mm / 20
        th_r, q_r = th_all[sel_r], q_all[sel_r]
        # 小角度：環很小，格寬照 r·sinθ 放寬到至少 1.5 個體素
        half = max(theta_bin_deg / 2, float(np.degrees(1.5 * spacing_mm / max(ri * 10, 1e-6))) / 2)
        for i, ti in enumerate(theta_deg):
            sel = np.abs(th_r - ti) <= half
            if sel.any():
                q_tab[i, j] = float(q_r[sel].mean())
    i90 = int(np.argmin(np.abs(np.asarray(theta_deg) - 90.0)))
    j1 = int(np.argmin(np.abs(np.asarray(r_cm) - 1.0)))
    q90 = q_tab[i90]
    g_l = q90 / q90[j1]
    f = q_tab / q90[None, :]
    lam = float(q90[j1] * tg43.geometry(1.0, 90.0, length_cm)) * 100.0  # Gy → cGy
    return {"lam": lam, "r_cm": list(r_cm), "g_L": g_l.tolist(), "theta_deg": list(theta_deg), "F": f.tolist()}


def compare(params: dict[str, Any], ref: TG43Source) -> dict[str, Any]:
    """MC 萃取的參數 ÷ 參考資料（同一組 r、θ；參考照 TG-43 的內插）。"""
    r = np.asarray(params["r_cm"], dtype=np.float64)
    th = np.asarray(params["theta_deg"], dtype=np.float64)
    g_ratio = np.asarray(params["g_L"]) / tg43.g_l(ref, r)
    rr, tt = np.meshgrid(r, th)
    f_ratio = np.asarray(params["F"]) / tg43.anisotropy(ref, rr, tt)
    # 劑量率（cGy h⁻¹ U⁻¹）的比：Λ·G·g·F 一起比
    g0 = tg43.geometry(1.0, 90.0, ref.active_length_cm)
    mc_rate = params["lam"] * tg43.geometry(rr, tt, ref.active_length_cm) / g0 * np.asarray(params["g_L"])[None, :]
    dose_ratio = mc_rate * np.asarray(params["F"]) / tg43.dose_rate(ref, rr, tt)
    return {"lambda_ratio": params["lam"] / ref.dose_rate_constant, "g_ratio": g_ratio, "f_ratio": f_ratio,
            "dose_ratio": dose_ratio}  # fmt: skip
