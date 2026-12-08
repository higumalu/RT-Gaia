"""條件 → 最佳化用的懲罰項（GPU 上算值與梯度）。

每一條條件（`goals.Goal`）換成一個可微分的懲罰 f(d) ≥ 0，條件達成時 f ＝ 0（或接近 0）：

| 條件 | 懲罰（d ＝ 結構裡每個體素的劑量，D ＝ 條件的劑量，N ＝ 體素數） |
|---|---|
| 最大 ≤ D（近似最大值也一樣） | mean(max(0, d − D)²)／D² |
| 最小 ≥ D | mean(max(0, D − d)²)／D² |
| 平均 ≤ D／≥ D | (max(0, ±(mean d − D))／D)² |
| D_v ≤ D、V_D ≤ v（最多 v 的體積超過 D） | Σ_{D < d ≤ D_v(目前)} (d − D)²／(N D²)（Wu & Mohan：只罰最好修的） |
| D_v ≥ D、V_D ≥ v（至少 v 的體積 ≥ D） | Σ_{D_v(目前) ≤ d < D} (D − d)²／(N D²) |
| gEUD ≤ D／≥ D | (max(0, ±(gEUD − D))／D)² |

HI、CI 不直接最佳化（只評估）；均勻與適形靠 target 的上下限與正常組織項。

**正常組織項**（`normal_tissue`，自動加、可以關）：身體裡 target 外面的體素，劑量上限隨離 target 的距離下降：
D_lim(r) ＝ Rx × max(f_end, f_start·e^{−k·(r − r0)})（預設 105% → 60%、k ＝ 0.05／mm、r0 ＝ 0），超過的二次懲罰。

權重：硬限制從 `CONSTRAINT_WEIGHT` 開始，最佳化一輪後還沒達成就乘 `CONSTRAINT_GROWTH`；
目標的權重 ＝ 使用者的權重 × 10^(3 − 優先序)（優先序 1 → ×100、3 → ×1、5 → ×0.01）。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from .goals import Goal

CONSTRAINT_WEIGHT = 100.0
CONSTRAINT_GROWTH = 5.0
CONSTRAINT_MAX_WEIGHT = 1e7
NTO_WEIGHT = 1.0
NTO_DEFAULT = {"enabled": True, "f_start": 1.05, "f_end": 0.6, "k_per_mm": 0.05, "r0_mm": 0.0}
NOT_OPTIMIZED = frozenset({"hi", "ci"})


@dataclass
class Term:
    kind: str
    """over／under／mean_over／mean_under／dvh_over／dvh_under／geud_over／geud_under／nto"""
    rows: Any
    """這個結構在 VOI 裡的列（CuPy int32）。"""
    dose: float
    weight: float
    role: str
    goal_id: str = ""
    fraction: float = 1.0
    """DVH 項：v（0–1，體積的比例）。"""
    a: float = 1.0
    limit: Any = None
    """正常組織項：每個體素自己的上限（CuPy float32）。"""
    label: str = ""
    extra: dict[str, Any] = field(default_factory=dict)
    sampler: Any = None
    """`sampling.Sampler`：在結構的子取樣點上評估（劑量 ＝ 內插）；None ＝ 用 `rows` 的體素中心。"""


def priority_weight(g: Goal) -> float:
    return float(g.weight) * 10.0 ** (3 - int(g.priority))


def terms_for(goal: Goal, rows: Any, n_voxels: int, voxel_cc: float) -> list[Term]:
    """一條條件 → 懲罰項（HI、CI 回空清單：只評估）。`rows` 是這個結構的 VOI 列。"""
    if goal.metric in NOT_OPTIMIZED or n_voxels == 0:
        return []
    w = CONSTRAINT_WEIGHT if goal.role == "constraint" else priority_weight(goal)
    base = {"weight": w, "role": goal.role, "goal_id": goal.goal_id, "label": goal.label()}
    m, p = goal.metric, goal.params
    up = goal.op == "<="
    total_cc = n_voxels * voxel_cc
    if m == "max":
        if up:
            return [Term(kind="over", rows=rows, dose=goal.value, **base)]
        # 最大值 ≥ D：至少一小塊（近似最大值的體積）≥ D
        frac = max(float(p.get("near_max_cc", 0.03)), voxel_cc) / max(total_cc, 1e-9)
        return [Term(kind="dvh_under", rows=rows, dose=goal.value, fraction=min(1.0, frac), **base)]
    if m == "min":
        if not up:
            return [Term(kind="under", rows=rows, dose=goal.value, **base)]
        frac = 1.0 - max(float(p.get("near_min_cc", 0.03)), voxel_cc) / max(total_cc, 1e-9)
        return [Term(kind="dvh_over", rows=rows, dose=goal.value, fraction=max(0.0, frac), **base)]
    if m == "mean":
        return [Term(kind="mean_over" if up else "mean_under", rows=rows, dose=goal.value, **base)]
    if m == "geud":
        return [
            Term(kind="geud_over" if up else "geud_under", rows=rows, dose=goal.value, a=float(p.get("a", 1)), **base)
        ]
    if m == "dose_at_volume":
        v = float(p.get("volume", 95))
        frac = v / 100.0 if p.get("volume_unit", "%") == "%" else v / max(total_cc, 1e-9)
        return [
            Term(kind="dvh_over" if up else "dvh_under", rows=rows, dose=goal.value, fraction=min(1.0, frac), **base)
        ]
    if m == "volume_at_dose":
        frac = goal.value / 100.0 if goal.unit == "%" else goal.value / max(total_cc, 1e-9)
        return [Term(kind="dvh_over" if up else "dvh_under", rows=rows, dose=float(p.get("dose_gy", 0)),
                     fraction=min(1.0, max(0.0, frac)), **base)]  # fmt: skip
    return []


def _quantile_dose(d: Any, frac: float) -> float:
    """至少 `frac` 的體積收到的劑量（＝ 第 (1 − frac) 分位）。"""
    import cupy as cp

    if d.size == 0:
        return 0.0
    q = min(1.0, max(0.0, 1.0 - frac))
    return float(cp.quantile(d, q))


def value_grad(t: Term, dose: Any) -> tuple[float, Any]:
    """一個項在目前劑量（VOI 全部）上的值與對 VOI 每個體素的梯度（CuPy，跟 dose 同長度；只有 t.rows 有值）。"""
    import cupy as cp

    d = t.sampler.take(dose) if t.sampler is not None else dose[t.rows]
    n = max(int(d.size), 1)
    D = max(float(t.dose), 1e-6)
    grad = cp.zeros_like(dose)
    k = t.kind
    if k == "over" or k == "under":
        diff = (d - D) if k == "over" else (D - d)
        pos = cp.maximum(diff, 0)
        val = float(cp.sum(pos * pos)) / (n * D * D)
        g = 2 * pos / (n * D * D) * (1 if k == "over" else -1)
    elif k == "nto":
        lim = t.limit
        pos = cp.maximum(d - lim, 0)
        val = float(cp.sum(pos * pos)) / (n * D * D)
        g = 2 * pos / (n * D * D)
    elif k in ("mean_over", "mean_under"):
        mean = float(cp.mean(d))
        diff = (mean - D) if k == "mean_over" else (D - mean)
        if diff <= 0:
            return 0.0, grad
        val = (diff / D) ** 2
        g = cp.full(d.shape, 2 * diff / (D * D) / n * (1 if k == "mean_over" else -1), dtype=dose.dtype)
    elif k in ("dvh_over", "dvh_under"):
        dv = _quantile_dose(d, t.fraction)
        if k == "dvh_over":
            sel = (d > D) & (d <= dv)
            diff = cp.where(sel, d - D, 0)
            g = 2 * diff / (n * D * D)
        else:
            sel = (d < D) & (d >= dv)
            diff = cp.where(sel, D - d, 0)
            g = -2 * diff / (n * D * D)
        val = float(cp.sum(diff * diff)) / (n * D * D)
    elif k in ("geud_over", "geud_under"):
        a = t.a
        dd = cp.maximum(d, 1e-6)
        if a > 0:
            mx = float(dd.max())
            s = cp.mean((dd / mx) ** a)
            eud = mx * float(s) ** (1 / a)
        else:
            s = cp.mean(dd**a)
            eud = float(s) ** (1 / a)
        diff = (eud - D) if k == "geud_over" else (D - eud)
        if diff <= 0:
            return 0.0, grad
        val = (diff / D) ** 2
        deud = (eud ** (1 - a)) / n * dd ** (a - 1)
        g = 2 * diff / (D * D) * deud * (1 if k == "geud_over" else -1)
    else:
        raise ValueError(f"不認得的項 {k}")
    if t.sampler is not None:
        return val, t.sampler.put(g.astype(dose.dtype))
    grad[t.rows] = g
    return val, grad


def nto_limits(distance_mm: np.ndarray, rx_gy: float, opts: dict[str, Any]) -> np.ndarray:
    o = {**NTO_DEFAULT, **(opts or {})}
    lim = rx_gy * np.maximum(
        o["f_end"], o["f_start"] * np.exp(-o["k_per_mm"] * np.maximum(distance_mm - o["r0_mm"], 0))
    )
    return lim.astype(np.float32)


def smoothness(x: Any, pairs: Any, scale: float) -> tuple[float, Any]:
    """相鄰子射束（同一列左右、上下列）權重差的平方和 ÷ (平均權重² × 對數) —— 讓通量好排葉片。"""
    import cupy as cp

    if pairs is None or pairs.shape[0] == 0 or scale <= 0:
        return 0.0, cp.zeros_like(x)
    # 在 CPU 上算（子射束只有幾萬個）：GPU 的原子加法加總順序不固定，同一個輸入結果不會逐位元相同
    xh = cp.asnumpy(x).astype(np.float64)
    pr = cp.asnumpy(pairs) if not isinstance(pairs, np.ndarray) else pairs
    a, b = pr[:, 0], pr[:, 1]
    diff = xh[a] - xh[b]
    mean = float(xh.mean()) + 1e-9
    norm = mean * mean * pr.shape[0]
    val = scale * float(np.sum(diff * diff)) / norm
    g = np.zeros_like(xh)
    np.add.at(g, a, 2 * scale * diff / norm)
    np.add.at(g, b, -2 * scale * diff / norm)
    return val, cp.asarray(g, dtype=x.dtype)


def neighbour_pairs(sets: list[Any]) -> np.ndarray:
    """每個射束裡相鄰的子射束（同一列 x 相鄰、同一個 x 上下列相鄰）→ (n, 2) 全域索引。"""
    out = []
    base = 0
    for s in sets:
        index = {(int(r), int(c)): base + i for i, (r, c) in enumerate(zip(s.row, s.col, strict=True))}
        for (r, c), i in index.items():
            for key in ((r, c + 1), (r + 1, c)):
                j = index.get(key)
                if j is not None:
                    out.append((i, j))
        base += s.n
    return np.asarray(out, dtype=np.int32).reshape(-1, 2)


def weight_label(t: Term) -> str:
    return f"{t.label} (w={t.weight:.3g})" if t.label else t.kind


def total(terms: list[Term], dose: Any) -> tuple[float, Any, list[float]]:
    import cupy as cp

    val = 0.0
    grad = cp.zeros_like(dose)
    parts = []
    for t in terms:
        v, g = value_grad(t, dose)
        val += t.weight * v
        grad += t.weight * g
        parts.append(v)
    return val, grad, parts


def finite(x: float) -> bool:
    return math.isfinite(x)
