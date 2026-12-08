"""多個建議計畫（多準則）：同一組硬限制、同一個劑量影響矩陣，目標之間不同的取捨 → Pareto 前緣上的幾個點。

## 取捨的軸（`axes`）

* `coverage`：target 上的目標（覆蓋、熱點）；
* 每個有目標的 OAR 一條軸（依優先序，最多 `MAX_AXES` 條）。

每一條軸一個「偏重」的點：那條軸的目標權重 × `EMPHASIS`；OAR 的軸另外把目標劑量往下拉到 × `STRETCH`（不只是做到條件，
是盡量更低）。加上原本的權重（平衡）就是幾個錨點。硬限制每個點都一樣要滿足（權重沿用、做不到照樣報告）。

## 導航

通量最佳化的劑量對子射束權重是線性的：錨點通量的凸組合 x ＝ Σ λ_i x_i 的劑量 ＝ Σ λ_i d_i（同一個引擎），所以在錨點之間
滑動可以即時看條件的值（`combine`）；選好的那一點再做葉片序列與 Monte Carlo（`run` 的 navigate 模式）。凸的條件
（最大、平均、gEUD a ≥ 1）在錨點都達成時凸組合也達成；DVH 類的不保證 —— 介面照實際算出來的值顯示。
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from . import fmo, imrt
from . import goals as gl
from . import objectives as ob

EMPHASIS = 10.0
STRETCH = 0.85
MAX_AXES = 4


@dataclass
class Axis:
    key: str
    label: str
    goal_ids: list[str]
    kind: str
    """`coverage`｜`oar`。"""


@dataclass
class Anchor:
    anchor_id: str
    label: str
    axis: str | None
    x: np.ndarray
    intensities: list[np.ndarray]
    dose_gy: np.ndarray
    evaluation: list[dict[str, Any]]
    feasible: bool
    violated: list[dict[str, Any]] = field(default_factory=list)


def axes(goals: list[gl.Goal], target_ids: set[str]) -> list[Axis]:
    objectives = [g for g in goals if g.role == "objective" and g.structure_id and g.metric not in ob.NOT_OPTIMIZED]
    out: list[Axis] = []
    cov = [g for g in objectives if g.structure_id in target_ids]
    if cov:
        out.append(Axis(key="coverage", label="target 覆蓋", goal_ids=[g.goal_id for g in cov], kind="coverage"))
    by_oar: dict[str, list[gl.Goal]] = {}
    for g in objectives:
        if g.structure_id not in target_ids:
            by_oar.setdefault(g.structure_id, []).append(g)
    ranked = sorted(by_oar.values(), key=lambda gs: (min(g.priority for g in gs), -len(gs), gs[0].structure))
    for gs in ranked[: MAX_AXES - len(out)]:
        out.append(Axis(key=f"oar:{gs[0].structure_id}", label=gs[0].structure, goal_ids=[g.goal_id for g in gs],
                        kind="oar"))  # fmt: skip
    return out


def emphasized(terms: list[ob.Term], axis: Axis) -> list[ob.Term]:
    """這條軸的目標加重（OAR 的另外把目標劑量往下拉）；其他項照舊。回新的清單（不改原本的項）。"""
    out = []
    ids = set(axis.goal_ids)
    for t in terms:
        if t.goal_id in ids and t.role == "objective":
            out.append(dataclasses.replace(t, weight=t.weight * EMPHASIS, dose=t.dose * _stretch(t, axis),
                                           extra=dict(t.extra)))  # fmt: skip
        else:
            out.append(dataclasses.replace(t, extra=dict(t.extra)))
    return out


UPPER = frozenset({"over", "mean_over", "dvh_over", "geud_over"})


def _stretch(t: ob.Term, axis: Axis) -> float:
    return STRETCH if axis.kind == "oar" and t.kind in UPPER else 1.0


def mixed_terms(terms: list[ob.Term], ax: list[Axis], weights: dict[str, float]) -> list[ob.Term]:
    """導航點的懲罰項：每個項的權重倍數與劑量倍數 ＝ 各錨點的倍數依 λ 加權（`f0` ＝ 平衡、`f1`… ＝ 各條軸）——
    DAO 照著導航點的取捨做，不會被拉回平衡的那一點。"""
    w = {k: max(0.0, float(v)) for k, v in weights.items()}
    total = sum(w.values()) or 1.0
    lam = {k: v / total for k, v in w.items()}
    out = []
    for t in terms:
        wm, dm = 0.0, 0.0
        for k, lk in lam.items():
            axis = ax[int(k[1:]) - 1] if k != "f0" and k[1:].isdigit() and 0 < int(k[1:]) <= len(ax) else None
            hit = axis is not None and t.goal_id in axis.goal_ids and t.role == "objective"
            wm += lk * (EMPHASIS if hit else 1.0)
            dm += lk * (_stretch(t, axis) if hit and axis is not None else 1.0)
        out.append(dataclasses.replace(t, weight=t.weight * wm, dose=t.dose * dm, extra=dict(t.extra)))
    return out


def combine(doses: list[np.ndarray], weights: list[float]) -> np.ndarray:
    """錨點劑量的凸組合（權重先正規化成總和 1、負的當 0）。"""
    w = np.clip(np.asarray(weights, dtype=np.float64), 0.0, None)
    if w.sum() <= 0:
        raise ValueError("導航的權重都是 0")
    w = w / w.sum()
    out = np.zeros_like(doses[0], dtype=np.float64)
    for d, wi in zip(doses, w, strict=True):
        if wi > 0:
            out += wi * np.where(np.isfinite(d), d, 0.0)
    nan = ~np.isfinite(doses[0])
    out[nan] = np.nan
    return out.astype(np.float32)


def anchor_points(
    base: Any, prep: Any, g: Any, voi: np.ndarray, goals: list[gl.Goal], ax: list[Axis], *, fractions: int,
    full_dose: Any, intensity_grids: Any, progress: Any = None,
) -> list[Anchor]:  # fmt: skip
    """每條軸一個偏重的錨點（從平衡的解出發，修正項更新一次）。`base` ＝ 平衡的 `imrt.FluenceResult`。"""
    import cupy as cp

    P0: fmo.Problem = fmo.unlocked(base.problem)
    voi_gpu = cp.asarray(voi)
    out = []
    for i, axis in enumerate(ax):
        P = dataclasses.replace(P0, terms=emphasized(P0.terms, axis))
        res = fmo.solve(P, base.fmo.x, max_outer=4)
        imrt.correct_per_beam(P, prep, g, base.sets, res.x, fractions, voi_gpu)
        res = fmo.solve(P, res.x, max_outer=3)
        inten = intensity_grids(base.sets, res.x)
        D = full_dose(prep, g, base.sets, inten, fractions)
        d_voi = cp.asnumpy(D.ravel()[voi_gpu])
        evaluation = fmo.evaluate(P, d_voi)
        st = {r["goal_id"]: r for r in evaluation}
        violated = [
            {"goal_id": x.goal_id, "label": x.label(), **{k: st[x.goal_id][k] for k in ("value", "margin")}}
            for x in goals
            if x.role == "constraint" and st.get(x.goal_id, {}).get("status") == "fail"
        ]
        out.append(
            Anchor(anchor_id=f"f{i + 1}", label=axis.label, axis=axis.key, x=res.x, intensities=inten,
                   dose_gy=cp.asnumpy(D), evaluation=evaluation, feasible=not violated, violated=violated)
        )  # fmt: skip
        if progress is not None:
            progress((i + 1) / len(ax))
    return out
