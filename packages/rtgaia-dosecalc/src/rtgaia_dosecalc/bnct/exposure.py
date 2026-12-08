"""BNCT 的照射量（監測量）與照射時間、照射當天的血硼修正。

照射量**不是** ∝ 1／血硼：氮、快中子、光子跟硼無關。每個結構每個體素的加權劑量（每單位監測量）寫成

  d(r; C) ＝ C · β(r) ＋ o(r)，β ＝ CBE · 組織／血比 · b（每 ppm 血硼），o ＝ RBE_N·n ＋ RBE_H·h ＋ w_γ·g

照射量 M 時劑量 ＝ M · d(r; C)。處方（例：腫瘤 D80 ＝ 20 Gy-Eq）或限制（例：黏膜最大 12 Gy-Eq）→
M ＝ 處方 ／ 指標(d(·; C))；同時檢查所有限制、取最嚴的。血硼改變後限制器官裡的最大點可能換位置
（硼與非硼的空間分布不同）：每次都在整個結構上重找，不只看計畫時的那一點。

監測量的單位依設施：反應爐是分裂游離腔的計數（THOR），加速器是質子電荷（mA·min、C）；這裡一律叫 MU，
由射源的 `monitor` 定義說明它是什麼、多快（MU/min）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

import numpy as np

METRIC = re.compile(r"^(max|mean|min|d(\d{1,2}(?:\.\d+)?))$")
CORRECTION_PPM_RANGE = (15.0, 35.0)
"""當天修正表的範圍（每 1 ppm 一列）。"""


def check_metric(metric: str) -> bool:
    return bool(METRIC.match(str(metric or "")))


def metric_value(values: np.ndarray, metric: str) -> float:
    """`max`、`mean`、`min`、`dXX`（XX% 體積至少受到的劑量：D80 ＝ 第 20 百分位）。空的 → nan。"""
    v = np.asarray(values, dtype=np.float64)
    if v.size == 0:
        return float("nan")
    m = METRIC.match(metric)
    if m is None:
        raise ValueError(f"不認得的指標 {metric}")
    if metric == "max":
        return float(v.max())
    if metric == "mean":
        return float(v.mean())
    if metric == "min":
        return float(v.min())
    return float(np.percentile(v, 100.0 - float(m.group(2))))


@dataclass
class StructureVoxels:
    """一個結構裡每個體素的 β（每 ppm 血硼）與 o（非硼），都是每單位監測量的加權劑量（Gy-Eq）。"""

    structure_id: str
    name: str
    beta: np.ndarray
    other: np.ndarray

    def per_mu(self, blood_ppm: float) -> np.ndarray:
        return blood_ppm * self.beta + self.other

    def metric_per_mu(self, metric: str, blood_ppm: float) -> float:
        return metric_value(self.per_mu(blood_ppm), metric)


@dataclass
class Exposure:
    monitor: float | None
    """MU；None ＝ 算不出來（處方的結構沒有劑量）。"""
    limiting: dict[str, Any] | None
    """決定照射量的那一條（處方或限制）。"""
    rows: list[dict[str, Any]]
    """每一條處方／限制：每 MU 的值、它允許的 MU、照這個照射量的值、達成與否。"""
    minutes: float | None


def solve(
    voxels: dict[str, StructureVoxels], blood_ppm: float, *, prescription: dict[str, Any] | None,
    constraints: list[dict[str, Any]], rate_mu_per_min: float | None = None, respect_limits: bool = True,
    fixed_monitor: float | None = None,
) -> Exposure:  # fmt: skip
    """處方與限制 → 照射量。

    * 有處方：M ＝ 處方 ÷ 指標（每 MU）；`respect_limits` 時再被每條限制的 M 上限壓住（取最小、標出是哪一條）。
    * 沒有處方（日本的做法：黏膜最大值限制、腫瘤劑量被動）：M ＝ 所有限制的最小。
    * `fixed_monitor`：照射量直接給（例：照計畫的 MU 看當天的血硼會給多少劑量）。"""
    rows: list[dict[str, Any]] = []
    candidates: list[tuple[float, dict[str, Any]]] = []
    if prescription and prescription.get("structure_id") in voxels:
        v = voxels[prescription["structure_id"]]
        per = v.metric_per_mu(prescription["metric"], blood_ppm)
        mu = float(prescription["dose_gy_eq"]) / per if per > 0 else None
        row = {"kind": "prescription", "structure_id": v.structure_id, "name": v.name,
               "metric": prescription["metric"], "goal_gy_eq": float(prescription["dose_gy_eq"]),
               "per_mu": per, "allowed_mu": mu}  # fmt: skip
        rows.append(row)
        if mu is not None:
            candidates.append((mu, row))
    for c in constraints:
        if c.get("structure_id") not in voxels:
            continue
        v = voxels[c["structure_id"]]
        per = v.metric_per_mu(c["metric"], blood_ppm)
        mu = float(c["limit_gy_eq"]) / per if per > 0 else None
        row = {"kind": "constraint", "structure_id": v.structure_id, "name": v.name, "metric": c["metric"],
               "goal_gy_eq": float(c["limit_gy_eq"]), "per_mu": per, "allowed_mu": mu}  # fmt: skip
        rows.append(row)
    rx_rows = [r for r in rows if r["kind"] == "prescription" and r["allowed_mu"] is not None]
    lim_rows = [r for r in rows if r["kind"] == "constraint" and r["allowed_mu"] is not None]
    monitor: float | None
    limiting = None
    if fixed_monitor is not None:
        monitor = float(fixed_monitor)
    elif rx_rows:
        monitor, limiting = rx_rows[0]["allowed_mu"], rx_rows[0]
        if respect_limits and lim_rows:
            tight = min(lim_rows, key=lambda r: r["allowed_mu"])
            if tight["allowed_mu"] < monitor:
                monitor, limiting = tight["allowed_mu"], tight
    elif lim_rows:
        limiting = min(lim_rows, key=lambda r: r["allowed_mu"])
        monitor = limiting["allowed_mu"]
    else:
        monitor = None
    for r in rows:
        r["value_gy_eq"] = None if monitor is None or r["per_mu"] is None else monitor * r["per_mu"]
        if r["value_gy_eq"] is None:
            r["met"] = None
        elif r["kind"] == "prescription":
            r["met"] = bool(r["value_gy_eq"] >= r["goal_gy_eq"] * (1 - 1e-6))
        else:
            r["met"] = bool(r["value_gy_eq"] <= r["goal_gy_eq"] * (1 + 1e-6))
        r["limiting"] = r is limiting
    minutes = monitor / rate_mu_per_min if monitor is not None and rate_mu_per_min else None
    return Exposure(monitor=monitor, limiting=limiting, rows=rows, minutes=minutes)


def correction_table(
    voxels: dict[str, StructureVoxels], *, prescription: dict[str, Any] | None, constraints: list[dict[str, Any]],
    planned_ppm: float, rate_mu_per_min: float | None = None, ppm_range: tuple[float, float] = CORRECTION_PPM_RANGE,
    respect_limits: bool = True,
) -> list[dict[str, Any]]:  # fmt: skip
    """照射當天的修正表：每個血硼值（每 1 ppm）要給的照射量、照射時間、是哪一條決定的，與計畫值的比。"""
    plan = solve(voxels, planned_ppm, prescription=prescription, constraints=constraints,
                 rate_mu_per_min=rate_mu_per_min, respect_limits=respect_limits)  # fmt: skip
    out = []
    lo, hi = ppm_range
    for ppm in np.arange(lo, hi + 0.5, 1.0):
        e = solve(voxels, float(ppm), prescription=prescription, constraints=constraints,
                  rate_mu_per_min=rate_mu_per_min, respect_limits=respect_limits)  # fmt: skip
        out.append({
            "blood_ppm": float(ppm),
            "monitor": e.monitor,
            "minutes": e.minutes,
            "limiting": e.limiting["name"] if e.limiting else None,
            "ratio_to_plan": (e.monitor / plan.monitor) if e.monitor and plan.monitor else None,
        })  # fmt: skip
    return out


def remaining_monitor(
    voxels: StructureVoxels, metric: str, goal_gy_eq: float, delivered: list[tuple[float, float]], next_ppm: float,
) -> float:  # fmt: skip
    """已照的各段（監測量, 那段的血硼）之後，用 `next_ppm` 還要照多少才讓指標到 `goal_gy_eq`。
    劑量是各段相加（每段用自己的血硼），所以最大點會隨各段的血硼移動 —— 不能只按比例換算。已經超過 → 0。"""
    done = sum(mu * (ppm * voxels.beta + voxels.other) for mu, ppm in delivered) if delivered else 0.0
    done = np.asarray(done, dtype=np.float64)
    nxt = voxels.per_mu(next_ppm)

    def value(m: float) -> float:
        return metric_value(done + m * nxt, metric)

    if value(0.0) >= goal_gy_eq:
        return 0.0
    hi = 1.0
    while value(hi) < goal_gy_eq:
        hi *= 2.0
        if hi > 1e12:
            raise ValueError("照射量發散：這個結構幾乎沒有劑量")
    lo = 0.0
    for _ in range(80):
        mid = 0.5 * (lo + hi)
        if value(mid) < goal_gy_eq:
            lo = mid
        else:
            hi = mid
    return hi


def neuthor_accumulated(
    count_rates: np.ndarray, cr_ref: float, dt_s: np.ndarray, boron_rate_plan: float, other_rate: float,
    bc_meas: float, bc_plan: float,
) -> float:  # fmt: skip
    """THOR 線上劑量（NeuTHOR，Huang 2023，依原文重建）：
    D ＝ Σ (CR／CR_ref) · [Ḋ_B · (BC_meas／BC_plan) ＋ Ḋ_other] · Δt。
    `boron_rate_plan`、`other_rate` 是 TPS 在計畫血硼 `bc_plan` 下、參考計數率時的劑量率（Gy/s）。"""
    cr = np.asarray(count_rates, dtype=np.float64) / float(cr_ref)
    dt = np.asarray(dt_s, dtype=np.float64)
    return float(np.sum(cr * (boron_rate_plan * bc_meas / bc_plan + other_rate) * dt))
