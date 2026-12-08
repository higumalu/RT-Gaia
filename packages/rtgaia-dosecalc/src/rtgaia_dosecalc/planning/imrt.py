"""IMRT 的通量最佳化流程：子射束 → 劑量影響矩陣 → 最佳化 → 完整 CCCS 劑量 → 修正項 → 再最佳化。

產出每個射束的理想通量（子射束格子上的 MU，還不能照射 —— 要葉片序列，見 `sequencing`）與完整的 CCCS 劑量。
"""

from __future__ import annotations

import dataclasses
import time
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from . import beamlets as bl
from . import fmo
from . import objectives as ob
from . import problem as pr

CORRECTION_ROUNDS = 2


@dataclass
class FluenceResult:
    fmo: fmo.FmoResult
    sets: list[bl.BeamletSet]
    intensities: list[np.ndarray]
    """每個射束一張 (葉片列, x 格) 的 MU（每次）。"""
    dose_gy: np.ndarray
    """計算網格上完整的 CCCS 劑量（整個療程，Gy）。"""
    evaluation: list[dict[str, Any]]
    timings: dict[str, float] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    problem: Any = None
    """`fmo.Problem`（劑量影響矩陣、懲罰項 —— 硬限制的權重是最後一輪的）：DAO 接著用。"""


def intensity_grids(sets: list[bl.BeamletSet], x: np.ndarray) -> list[np.ndarray]:
    out, a = [], 0
    for s in sets:
        grid = np.zeros((len(s.beam.rows()) - 1, len(s.x_edges) - 1))
        grid[s.row, s.col] = x[a : a + s.n]
        out.append(grid)
        a += s.n
    return out


def full_dose(
    prep: Any, g: Any, sets: list[bl.BeamletSet], intensities: list[np.ndarray], fractions: int,
    per_beam_voi: Any = None,
) -> Any:  # fmt: skip
    """理想通量的完整 CCCS 劑量（GPU 陣列，Gy）：每個射束一張通量圖（焦點模糊、離軸、機頭散射）。
    `per_beam_voi`（VOI 的平坦索引，CuPy）→ 回 (總劑量, 每個射束在 VOI 的劑量)，給逐射束的修正項用。"""
    import cupy as cp

    from ..cccs import engine as cccs
    from ..cccs import fluence as fl

    scale = np.float32(cccs.gy_per_raw(prep, fractions))
    out = g.zeros()
    parts = []
    for s, inten in zip(sets, intensities, strict=True):
        if s.n == 0 or not np.any(inten > 0):
            if per_beam_voi is not None:
                parts.append(cp.zeros(int(per_beam_voi.size), dtype=cp.float32))
            continue
        fm = fl.intensity_map(s.beam, None, prep.model, inten, s.x_edges, s.beam.rows(), ref_mean=prep.ref_mean)
        if per_beam_voi is None:
            cccs.static_dose(prep, g, s.beam, fm, out)
            continue
        one = cccs.static_dose(prep, g, s.beam, fm)
        out += one
        parts.append(one.ravel()[per_beam_voi] * scale)
    total = out * scale
    return total if per_beam_voi is None else (total, parts)


def correct_per_beam(
    P: fmo.Problem, prep: Any, g: Any, sets: list[bl.BeamletSet], x: np.ndarray, fractions: int, voi: Any
) -> Any:  # fmt: skip
    """完整 CCCS 劑量（回傳）→ 逐射束、跟著通量縮放的修正項（`fmo.correct`）。"""
    D, parts = full_dose(prep, g, sets, intensity_grids(sets, x), fractions, per_beam_voi=voi)
    groups, a = [], 0
    for s, part in zip(sets, parts, strict=True):
        groups.append((slice(a, a + s.n), part))
        a += s.n
    fmo.correct(P, x, D.ravel()[voi], groups)
    return D


def build_problem(
    prep: Any, g: Any, pp: pr.Prepared, goals: list[Any], sets: list[bl.BeamletSet], *, fractions: int,
    smoothing: float = 0.0, radius_mm: float = bl.DEFAULT_RADIUS_MM, progress: Any = None,
) -> fmo.Problem:  # fmt: skip
    """劑量影響矩陣 ＋ 懲罰項 → 最佳化問題（還沒解）。"""
    import cupy as cp

    dm = bl.dose_matrix(prep, g, sets, pp.voi, fractions=fractions, radius_mm=radius_mm, progress=progress)
    return fmo.Problem(
        A=dm.A, terms=pp.terms, goals=goals, rows=pp.rows, voxel_cc=float(np.prod(g.spacing)) / 1000.0,
        smoothing=smoothing, pairs=cp.asarray(ob.neighbour_pairs(sets)), samplers=pp.samplers,
    )  # fmt: skip


def optimize_fluence(
    prep: Any, g: Any, pp: pr.Prepared, goals: list[Any], sets: list[bl.BeamletSet], *, fractions: int,
    smoothing: float = 0.0, radius_mm: float = bl.DEFAULT_RADIUS_MM, correction_rounds: int = CORRECTION_ROUNDS,
    progress: Any = None, efficiency: float = 0.0,
) -> FluenceResult:  # fmt: skip
    import cupy as cp

    t0 = time.time()

    def prog(stage: str, f: float) -> None:
        if progress is not None:
            progress(stage, f)

    P = build_problem(prep, g, pp, goals, sets, fractions=fractions, smoothing=smoothing, radius_mm=radius_mm,
                      progress=lambda f: prog("dose_matrix", f))  # fmt: skip
    t_matrix = time.time() - t0
    x = fmo.initial_x(P, pp.rx_gy or 1.0, pp.target_rows)
    res = fmo.solve_prioritized(P, x, progress=lambda f: prog("optimizing", f), efficiency=efficiency)
    voi = cp.asarray(pp.voi)
    # 每一輪：完整 CCCS 劑量 → 修正項 → 再解；用完整劑量判定，留違反最少（一樣的話目標比較好）的那一輪
    best = None
    for k in range(correction_rounds + 1):
        D = correct_per_beam(P, prep, g, sets, res.x, fractions, voi)
        d_voi = cp.asnumpy(D.ravel()[voi])
        st = {r["goal_id"]: r for r in fmo.evaluate(P, d_voi)}
        score = (fmo.violation(P, st), fmo.objective_shortfall(P, st))
        if best is None or score < best[0]:
            best = (score, res, D, d_voi, dataclasses.replace(P.correction) if P.correction else None)
        if k == correction_rounds:
            break
        res = fmo.solve(P, res.x, max_outer=4, progress=lambda f, k=k: prog(f"correction {k + 1}", f))
    _score, res, D, d_voi, P.correction = best
    inten = intensity_grids(sets, res.x)
    evaluation = [r for r in fmo.evaluate(P, d_voi) if not fmo.is_lock(r["goal_id"])]
    return FluenceResult(
        fmo=res, sets=sets, intensities=inten, dose_gy=cp.asnumpy(D), evaluation=evaluation,
        timings={"dose_matrix": round(t_matrix, 2), "total": round(time.time() - t0, 2)}, notes=list(pp.notes),
        problem=P,
    )  # fmt: skip
