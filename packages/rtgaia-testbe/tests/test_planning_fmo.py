"""通量最佳化（實驗用）：跟著通量縮放的修正項、依優先序最佳化的鎖。

修正項與最佳化要 GPU（CuPy）；鎖的規則是純 Python。小例子（三個體素、兩個子射束）可以手算：
T1（體素 1 ＝ x1）平均 ≥ 10（優先序 1）、T2（體素 2 ＝ x2）平均 ≥ 10（優先序 2）、OAR（體素 3 ＝ x1 ＋ x2）最大 ≤ 15
（硬限制）。只用權重（100 比 10）的二次懲罰會停在 x1 ≈ 9.55；依優先序的話 x1 先做到 10、x2 只剩 5。
"""

from __future__ import annotations

import numpy as np
import pytest
from rtgaia_dosecalc import gpumc
from rtgaia_dosecalc.planning import fmo
from rtgaia_dosecalc.planning import goals as gl

needs_gpu = pytest.mark.skipif(not gpumc.status()["ready"], reason="沒有 GPU")


def _goal(**kw):  # type: ignore[no-untyped-def]
    g, why = gl.check_goal({"unit": "Gy", "params": {}, **kw})
    assert g is not None, why
    return g


def test_lock_rule() -> None:
    cov = _goal(structure="PTV", structure_id="p", metric="mean", op=">=", value=50, role="objective", priority=1)
    met = fmo._lock_goal(cov, 51.0)
    assert met is not None and met.value == 50 and met.role == "constraint" and fmo.is_lock(met.goal_id)
    short = fmo._lock_goal(cov, 48.0)
    assert short is not None
    assert short.value == pytest.approx(48.0 * (1 - fmo.LOCK_SLACK)), "沒達成的鎖在達成值（往差的方向一點）"
    oar = _goal(structure="Cord", structure_id="c", metric="mean", op="<=", value=20, role="objective", priority=2)
    assert fmo._lock_goal(oar, 25.0).value == pytest.approx(25.0 * (1 + fmo.LOCK_SLACK))  # type: ignore[union-attr]
    assert fmo._lock_goal(oar, None) is None


def _toy():  # type: ignore[no-untyped-def]
    import cupy as cp
    import cupyx.scipy.sparse as cps
    from rtgaia_dosecalc.planning import objectives as ob
    from rtgaia_dosecalc.planning.spmv import DetCSR

    A = DetCSR(cps.csr_matrix(cp.asarray(np.array([[1, 0], [0, 1], [1, 1]], dtype=np.float32))))
    goals = [
        _goal(goal_id="t1", structure="T1", structure_id="t1", metric="mean", op=">=", value=10, role="objective",
              priority=1),
        _goal(goal_id="t2", structure="T2", structure_id="t2", metric="mean", op=">=", value=10, role="objective",
              priority=2),
        _goal(goal_id="o", structure="OAR", structure_id="o", metric="max", op="<=", value=15, role="constraint",
              params={"near_max_cc": 0}),
    ]  # fmt: skip
    rows = {"t1": cp.asarray([0], dtype=cp.int32), "t2": cp.asarray([1], dtype=cp.int32),
            "o": cp.asarray([2], dtype=cp.int32)}  # fmt: skip
    terms = [t for g in goals for t in ob.terms_for(g, rows[g.structure_id], 1, 1.0)]
    return fmo.Problem(A=A, terms=terms, goals=goals, rows=rows, voxel_cc=1.0)


@needs_gpu
def test_prioritized_optimization_fills_priority_one_first() -> None:
    weighted = fmo.solve(_toy(), np.array([1.0, 1.0]))
    prio = fmo.solve_prioritized(_toy(), np.array([1.0, 1.0]))
    w = {e["goal_id"]: e["value"] for e in weighted.evaluation}
    p = {e["goal_id"]: e["value"] for e in prio.evaluation}
    assert w["t1"] < 9.8, "只用權重：優先序 1 也讓了一些給優先序 2"
    assert p["t1"] >= 9.95 and p["o"] <= 15.0 + 1e-3, "依優先序：優先序 1 先做滿、硬限制守住"
    assert 4.0 <= p["t2"] <= 15.0 - p["t1"] + 1e-3, "優先序 2 只用剩下的（硬限制的內部餘裕留一點）"
    assert not any(fmo.is_lock(e["goal_id"]) for e in prio.evaluation), "內部的鎖不出現在結果"


@needs_gpu
def test_correction_scales_with_each_group_fluence() -> None:
    import cupy as cp

    P = _toy()
    x0 = cp.asarray([2.0, 3.0], dtype=cp.float32)
    true = cp.asarray([2.5, 3.0, 6.0], dtype=cp.float32)  # 矩陣少算的：體素 1 ＋0.5、體素 3 ＋1
    per_beam = [(slice(0, 1), cp.asarray([2.5, 0.0, 2.6])), (slice(1, 2), cp.asarray([0.0, 3.0, 3.4]))]
    fmo.correct(P, x0, true, groups=per_beam)
    assert cp.allclose(fmo.dose_of(P, x0), true), "在建立的通量上剛好等於真正的劑量"
    x = cp.asarray([4.0, 3.0], dtype=cp.float32)
    # 第一組（子射束 0）通量加倍 → 它的修正（體素 1 ＋0.5、體素 3 ＋0.6）跟著加倍
    assert cp.allclose(fmo.dose_of(P, x), cp.asarray([5.0, 3.0, 8.6])), "修正項跟著那一組的通量縮放"
    f = fmo._fun(P, P.terms)
    v, g = f(np.array([4.0, 3.0]))
    eps = 1e-3
    fd = [(f(np.array([4.0, 3.0]) + eps * e)[0] - f(np.array([4.0, 3.0]) - eps * e)[0]) / (2 * eps) for e in np.eye(2)]
    assert np.allclose(g, fd, rtol=1e-3, atol=1e-6), "梯度含修正項的部分"


@needs_gpu
def test_aperture_mu_cost_does_not_switch_the_plan_off() -> None:
    """起點的硬限制違反很大（硬限制權重被通量最佳化加到上限）時，MU 代價不能跟著那個違反一起放大：
    違反解掉後每 MU 的代價比剩下的目標大好幾個量級，整個計畫 MU 歸零（C 形 hard VMAT 0 MU）。"""
    from rtgaia_dosecalc.planning import dao
    from rtgaia_dosecalc.planning import sequencing as sq

    P = _toy()
    for t in P.terms:
        if t.role == "constraint":
            t.weight = 1e7
    P.mu_weight = 0.002
    # 一列兩個子射束；兩個開口各蓋一個（只最佳化 MU）。起點 x ＝ (60, 60) → OAR 120（上限 15）
    ap = dao.BeamApertures(beam_index=0, cols=slice(0, 2), rows=np.zeros(2, dtype=int), x0=np.array([-10.0, 0.0]),
                           x1=np.array([0.0, 10.0]),
                           segments=[sq.Segment(a=np.array([-10.0]), b=np.array([0.0]), mu=60.0),
                                     sq.Segment(a=np.array([0.0]), b=np.array([10.0]), mu=60.0)],
                           jaw_x=(-10.0, 10.0), jaw_y=(-5.0, 5.0), open_rows=np.arange(1))  # fmt: skip
    model = dao.Model([ap], 2, leaves=False)
    dao.optimize(P, model)
    x1, x2 = model.fluence()
    assert x1 + x2 <= 15.0 * 1.02, "硬限制守住"
    assert x1 + x2 >= 13.0 and min(x1, x2) >= 5.0, f"不是把整個計畫關掉（舊的是 0, 0）：x ＝ ({x1:.2f}, {x2:.2f})"
