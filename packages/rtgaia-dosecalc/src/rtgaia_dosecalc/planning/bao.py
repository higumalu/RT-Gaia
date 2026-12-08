"""自動選角（beam angle optimization，IMRT）：候選方向（每 `STEP_DEG` 一個，共面）一起做通量最佳化，加群組稀疏的
懲罰讓用不到的方向權重趨近 0，再依每個方向對 target 劑量的貢獻挑前 N 個。

群組稀疏：每個子射束的線性懲罰 λ·w_b（同一個方向的子射束共用 w_b）；每一輪依那個方向目前的平均權重重新加權
w_b ＝ 1／(平均 ÷ 全部平均 ＋ ε)（reweighted L1：貢獻小的方向懲罰越來越大）。λ 讓懲罰在起點是劑量目標的
`KAPPA` 倍。挑的時候相鄰兩個方向至少差 `MIN_SEPARATION_DEG`。
"""

from __future__ import annotations

from typing import Any

import numpy as np

from . import fmo
from . import objectives as ob
from .beamlets import BeamGeometry, BeamletSet

STEP_DEG = 20.0
ROUNDS = 3
KAPPA = 0.3
EPS = 0.1
MIN_SEPARATION_DEG = 40.0


def candidates(template: BeamGeometry, step: float = STEP_DEG) -> list[BeamGeometry]:
    """共面的候選方向（准直器、床、等中心照 `template`）。"""
    out = []
    for i in range(int(round(360.0 / step))):
        g = (i * step) % 360.0
        out.append(BeamGeometry(name=f"G{int(round(g)):03d}", gantry_deg=g, collimator_deg=template.collimator_deg,
                                couch_deg=template.couch_deg, isocenter_lps=template.isocenter_lps,
                                sad_mm=template.sad_mm, patient_position=template.patient_position,
                                leaf_boundaries_mm=template.leaf_boundaries_mm))  # fmt: skip
    return out


def select(
    P: fmo.Problem, sets: list[BeamletSet], target_rows: Any, rx_gy: float, n: int
) -> tuple[list[int], list[float]]:
    """回 (挑到的方向索引（依機架角排序）, 每個候選方向的分數)。`P` 是候選方向全部的子射束組成的問題。"""
    import cupy as cp

    slices = []
    a = 0
    for s in sets:
        slices.append(slice(a, a + s.n))
        a += s.n
    x = fmo.initial_x(P, rx_gy or 1.0, target_rows)
    w = np.ones(len(sets))
    for _ in range(ROUNDS):
        xg = cp.asarray(x, dtype=cp.float32)
        f_dose = float(ob.total(P.terms, fmo.dose_of(P, xg))[0])
        per = np.zeros(int(P.A.shape[1]))
        for wb, sl in zip(w, slices, strict=True):
            per[sl] = wb
        lam = KAPPA * f_dose / max(float(per @ x), 1e-12)
        P.l1 = cp.asarray(lam * per, dtype=cp.float32)
        res = fmo.solve(P, x, max_outer=2)
        x = res.x
        means = np.array([x[sl].mean() if sl.stop > sl.start else 0.0 for sl in slices])
        w = 1.0 / (means / max(float(means.mean()), 1e-12) + EPS)
    P.l1 = None
    # 分數：這個方向單獨對 target 的平均劑量
    scores = []
    for sl in slices:
        xb = np.zeros_like(x)
        xb[sl] = x[sl]
        d = fmo.dose_of(dataclass_copy(P), cp.asarray(xb, dtype=cp.float32))
        scores.append(float(cp.mean(d[target_rows])) if target_rows is not None else float(xb.sum()))
    order = np.argsort(scores)[::-1]
    chosen: list[int] = []
    for i in order:
        if len(chosen) >= n:
            break
        g = sets[int(i)].beam.gantry_deg
        if all(abs(((g - sets[j].beam.gantry_deg + 180) % 360) - 180) >= MIN_SEPARATION_DEG - 1e-6 for j in chosen):
            chosen.append(int(i))
    chosen.sort(key=lambda j: sets[j].beam.gantry_deg)
    return chosen, scores


def dataclass_copy(P: fmo.Problem) -> fmo.Problem:
    """沒有修正項的同一個問題（單一方向的貢獻不要加上整份計畫的修正）。"""
    import dataclasses

    return dataclasses.replace(P, correction=None)
