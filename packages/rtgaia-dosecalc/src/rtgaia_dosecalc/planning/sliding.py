"""Sliding window（動態 MLC 的 IMRT）：理想通量 → 每對葉片單向掃過射野的軌跡（leaf motion calculator）。

## 演算法（Spirou & Chui, Med Phys 1994；Stein et al. 1994）

一列葉片的通量剖面 I(x)（MU）。前葉（B 側，往右開）在累積 MU t_lead(x) 經過 x，後葉（A 側）在 t_trail(x) 經過 x：
x 這一點照到的 ＝ t_trail(x) − t_lead(x) ＝ I(x)。兩片都盡量用最快的速度 v（mm／MU）走：

* 平的地方兩片一起走：dt ＝ dx／v；
* 通量往上跳 ΔI：後葉停在那裡等 ΔI MU；往下跳：前葉停 ΔI MU。

這一列需要的 MU ＝ W／v ＋ Σ（往上跳的總和）。整個射束的 MU ＝ 各列的最大值；比較短的列用比較慢的速度
（v_r ＝ W_r／(T − J_r)），通量不變、葉片不超速。整列都是 0 的葉片對關著停在 X jaw 後面。

## DLG

開口的有效寬度 ＝ 實際間隙 ＋ DLG（葉端透光）：實際位置 ＝ 有效位置往內各縮 DLG／2；縮完間隙小於 `MIN_GAP_MM`
的地方兩片從中間撐開到最小間隙（多出來的一點通量由最佳化的修正項補）。

## 控制點

照射時葉片在控制點之間線性移動；劑量引擎每一段用中點的開口算。控制點放在每一列的轉折點上會太多，所以照 MU
均勻取、間隔讓任何一片葉片一段裡最多走 `CP_LEAF_STEP_MM`（預設 2 mm，跟臨床 sliding window 的密度差不多）。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

import numpy as np

from ..delivery import Beam, ControlPoint, Delivery
from . import sequencing as sq
from .beamlets import BeamletSet

DEFAULT_LEAF_SPEED_MM_S = 25.0
DOSE_RATE_MU_PER_MIN = {"STANDARD": 600.0, "FFF": 1400.0}
CP_LEAF_STEP_MM = 2.0
MAX_CONTROL_POINTS = 320
"""每個射束最多幾個控制點（臨床 sliding window 計畫常見的上限）：超過的話控制點間隔放大，一段葉片可以走超過 2 mm。"""
MIN_GAP_MM = 0.5
ZERO_MU = 1e-6
DECOMPOSE_RIDGE = 0.1


def mm_per_mu(leaf_speed_mm_s: float, fluence_mode: str) -> float:
    """葉片最快每 MU 走幾 mm（最大劑量率時）。"""
    dr = DOSE_RATE_MU_PER_MIN.get(str(fluence_mode).upper(), 600.0) / 60.0
    return leaf_speed_mm_s / dr


@dataclass
class RowSweep:
    """一列葉片：有效邊緣的位置對累積 MU 的折線（`np.interp` 用；t 不遞減）。"""

    t_lead: np.ndarray
    x_lead: np.ndarray
    t_trail: np.ndarray
    x_trail: np.ndarray
    jumps: float
    """往上跳的總和（後葉停下來等的 MU）。"""
    width: float


def row_sweep(profile: np.ndarray, x_edges: np.ndarray, lo: int, hi: int) -> RowSweep | None:
    """一列的剖面（每格 MU）在格子 [lo, hi) 上掃 → 速度先當 1 mm／MU 的折線（`_scaled` 再換算）；整列是 0 → None。

    每一列都掃整個射野（所有列的範圍）：通量是 0 的地方葉片關著一起走過去，葉端的漏光分散在整個射野；
    如果停在自己的起點等其他列，整個射束的 MU 都從同一條縫漏出去，會是一條熱線。"""
    if not np.any(profile > ZERO_MU):
        return None
    p = np.concatenate([[0.0], np.maximum(profile[lo:hi], 0.0), [0.0]])
    xe = x_edges[lo : hi + 1]
    # 在每個邊界 x_j：先處理跳（停下來），再往右走到下一個邊界
    tl, xl, tt, xt = [0.0], [float(xe[0])], [0.0], [float(xe[0])]
    t_lead = t_trail = 0.0
    jumps = 0.0
    for j in range(len(xe)):
        dI = p[j + 1] - p[j]
        if dI > 0:
            t_trail += dI
            jumps += dI
            tt.append(t_trail)
            xt.append(float(xe[j]))
        elif dI < 0:
            t_lead += -dI
            tl.append(t_lead)
            xl.append(float(xe[j]))
        if j + 1 < len(xe):
            dx = float(xe[j + 1] - xe[j])
            t_lead += dx
            t_trail += dx
            tl.append(t_lead)
            xl.append(float(xe[j + 1]))
            tt.append(t_trail)
            xt.append(float(xe[j + 1]))
    return RowSweep(np.asarray(tl), np.asarray(xl), np.asarray(tt), np.asarray(xt), jumps, float(xe[-1] - xe[0]))


def _scaled(s: RowSweep, v: float, total: float) -> tuple[np.ndarray, np.ndarray]:
    """這一列的「走」用速度 v_r 讓它剛好在 total MU 走完（停下來的時間不變）→ 兩條折線的 t。"""
    move = total - s.jumps
    k = move / max(s.width, 1e-9)  # 每 mm 幾 MU（≥ 1／v）
    k = max(k, 1.0 / v)

    def rescale(t: np.ndarray, x: np.ndarray) -> np.ndarray:
        # t ＝ 走的距離 ＋ 停的 MU；走的距離 ＝ x − x0（單調）→ 換成 k·(x − x0) ＋ 停的 MU
        travelled = x - x[0]
        return k * travelled + (t - travelled)

    return rescale(s.t_lead, s.x_lead), rescale(s.t_trail, s.x_trail)


@dataclass
class BeamSweep:
    total_mu: float
    rows: list[tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray] | None]
    """每一列 (t_lead, x_lead, t_trail, x_trail)；None ＝ 關著。"""
    jaw_x: tuple[float, float]
    jaw_y: tuple[float, float]
    park_x: float


def sweep_beam(intensity: np.ndarray, x_edges: np.ndarray, leaf_bounds: np.ndarray, v: float) -> BeamSweep | None:
    """`intensity[row, col]`（MU）→ 每列的軌跡；全部是 0 → None。"""
    cols = np.flatnonzero(np.any(intensity > ZERO_MU, axis=0))
    if not len(cols):
        return None
    lo, hi = int(cols[0]), int(cols[-1]) + 1
    sweeps = [row_sweep(intensity[r], x_edges, lo, hi) for r in range(intensity.shape[0])]
    live = [s for s in sweeps if s is not None]
    if not live:
        return None
    total = max(s.width / v + s.jumps for s in live)
    rows: list[tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray] | None] = []
    for s in sweeps:
        if s is None:
            rows.append(None)
            continue
        tl, tt = _scaled(s, v, total)
        rows.append((tl, s.x_lead, tt, s.x_trail))
    open_rows = [r for r, s in enumerate(sweeps) if s is not None]
    x_lo = min(float(s.x_lead[0]) for s in live)
    x_hi = max(float(s.x_lead[-1]) for s in live)
    m = sq.JAW_MARGIN_MM
    jaw_x = (x_lo - m, x_hi + m)
    jaw_y = (float(leaf_bounds[min(open_rows)]) - m, float(leaf_bounds[max(open_rows) + 1]) + m)
    return BeamSweep(total_mu=float(total), rows=rows, jaw_x=jaw_x, jaw_y=jaw_y,
                     park_x=max(-sq.LEAF_LIMIT_MM, jaw_x[0] - sq.PARK_MM))  # fmt: skip


def positions(bs: BeamSweep, t: float, dlg_half: float) -> tuple[np.ndarray, np.ndarray]:
    """累積 MU t 時每對葉片的實際位置 (A, B)。"""
    n = len(bs.rows)
    a = np.full(n, bs.park_x)
    b = np.full(n, bs.park_x)
    for r, row in enumerate(bs.rows):
        if row is None:
            continue
        tl, xl, tt, xt = row
        lead = float(np.interp(t, tl, xl))
        trail = float(np.interp(t, tt, xt))
        pa, pb = trail + dlg_half, lead - dlg_half
        if pb - pa < MIN_GAP_MM:
            c = 0.5 * (pa + pb)
            pa, pb = c - MIN_GAP_MM / 2, c + MIN_GAP_MM / 2
        a[r], b[r] = pa, pb
    return a, b


def sample_times(bs: BeamSweep, *, step_mm: float = CP_LEAF_STEP_MM, max_cps: int = MAX_CONTROL_POINTS) -> np.ndarray:
    """控制點的累積 MU：均勻取，任何葉片一段最多走 `step_mm`。"""
    probe = np.linspace(0.0, bs.total_mu, 2001)
    fastest = 0.0
    for row in bs.rows:
        if row is None:
            continue
        tl, xl, tt, xt = row
        for tp, xp in ((tl, xl), (tt, xt)):
            x = np.interp(probe, tp, xp)
            fastest = max(fastest, float(np.abs(np.diff(x)).max() / (probe[1] - probe[0])))
    n = int(math.ceil(bs.total_mu * fastest / step_mm)) if fastest > 0 else 1
    n = min(max(n, 2), max_cps - 1)
    return np.linspace(0.0, bs.total_mu, n + 1)


def decompose(inten: np.ndarray, layers: Any, ridge: float = DECOMPOSE_RIDGE) -> tuple[np.ndarray, np.ndarray]:
    """雙層：有效列（5 mm）的通量 → (下層每片的剖面, 上層每片的剖面)，下(r) ＋ 上(r) ≈ 有效列 r 的通量。
    每個有效列剛好在一片下層、一片上層葉子底下 → 逐欄非負最小平方（多一個自由度：小小的 ridge 偏向兩層各一半）。"""
    from scipy.optimize import nnls

    R, C = inten.shape
    nl, nu = layers.n_lower, layers.n_upper
    M = np.zeros((R, nl + nu))
    M[np.arange(R), layers.of_lower] = 1.0
    ok = layers.of_upper >= 0
    M[np.arange(R)[ok], nl + layers.of_upper[ok]] = 1.0
    A = np.vstack([M, ridge * np.eye(nl + nu)])
    cnt_l = np.maximum(np.bincount(layers.of_lower, minlength=nl), 1)
    cnt_u = np.maximum(np.bincount(layers.of_upper[ok], minlength=nu), 1)
    lower = np.zeros((nl, C))
    upper = np.zeros((nu, C))
    for c in range(C):
        col = np.maximum(inten[:, c], 0.0)
        if not np.any(col > ZERO_MU):
            continue
        half = np.concatenate([0.5 * np.bincount(layers.of_lower, col, nl) / cnt_l,
                               0.5 * np.bincount(layers.of_upper[ok], col[ok], nu) / cnt_u])  # fmt: skip
        sol, _ = nnls(A, np.concatenate([col, ridge * half]))
        lower[:, c], upper[:, c] = sol[:nl], sol[nl:]
    return lower, upper


def to_delivery(
    sets: list[BeamletSet], intensities: list[np.ndarray], model: dict[str, Any], *, fractions: int, v: float,
    dlg_half: float, mu_scale: float = 1.0, machine: str = "", plan_label: str = "RTG-SUGGEST", layers: Any = None,
) -> tuple[Delivery, list[BeamSweep | None]]:  # fmt: skip
    """`layers`（雙層 MLC，`dual.Layers`）：每個方向兩個射束 —— 有效列的通量分解成下層與上層的剖面（`decompose`），
    第一個射束下層掃、上層開到外框當備援，第二個上層掃、下層當備援；兩次的通量相加 ＝ 5 mm 解析度（MU 比較多）。"""
    beams = []
    sweeps: list[BeamSweep | None] = []
    for s, inten in zip(sets, intensities, strict=True):
        g = s.beam
        parts: list[tuple[str, np.ndarray, Any]] = [("", inten, g.rows())]
        if layers is not None:
            lo, up = decompose(inten, layers)
            parts = [("-L", lo, layers.lower), ("-U", up, layers.upper)]
        for suffix, prof, bounds in parts:
            bs = sweep_beam(prof, s.x_edges, np.asarray(bounds), v)
            sweeps.append(bs)
            if bs is None:
                continue
            cps = []
            for t in sample_times(bs):
                a, b = positions(bs, float(t), dlg_half)
                cp = ControlPoint(float(t) * mu_scale, g.gantry_deg, g.collimator_deg, g.couch_deg,
                                  jaw_x=bs.jaw_x, jaw_y=bs.jaw_y, mlc_a=[float(x) for x in a],
                                  mlc_b=[float(x) for x in b])  # fmt: skip
                if layers is not None:
                    _backup_layer(cp, bs, layers, model, modulating="upper" if suffix == "-U" else "lower")
                cps.append(cp)
            n = len(beams) + 1
            beams.append(
                Beam(
                    number=n, name=(g.name[: 16 - len(suffix)] + suffix) or f"B{n}",
                    energy_mv=float(model["energy_mv"]), fluence_mode=str(model["fluence_mode"]), sad_mm=g.sad_mm,
                    isocenter_lps=tuple(g.isocenter_lps), patient_position=g.patient_position,
                    mu=float(bs.total_mu * mu_scale), control_points=cps,
                    leaf_boundaries_mm=[float(x) for x in (layers.lower if layers is not None else bounds)],
                    machine=machine, mlc_devices=list(model.get("mlc_devices") or ["MLCX"]),
                    leaf2_boundaries_mm=[float(x) for x in layers.upper] if layers is not None else None,
                )
            )  # fmt: skip
    return Delivery(beams=beams, fractions=fractions, plan_label=plan_label), sweeps


def _backup_layer(cp: ControlPoint, bs: BeamSweep, layers: Any, model: dict[str, Any], modulating: str) -> None:
    """雙層：掃的那一層照軌跡；另一層每片開到它蓋住的、在掃的葉片的外框（都沒在掃 → 關在停的地方）；
    jaw 寫固定主準直器的。"""
    from . import dual

    ma, mb = np.asarray(cp.mlc_a), np.asarray(cp.mlc_b)
    live = np.array([row is not None for row in bs.rows])
    ok = layers.of_upper >= 0
    if modulating == "lower":
        src_of, dst_of, n_dst = layers.of_lower[ok], layers.of_upper[ok], layers.n_upper
    else:
        src_of, dst_of, n_dst = layers.of_upper[ok], layers.of_lower[ok], layers.n_lower
    sel = live[src_of]
    da = np.full(n_dst, np.inf)
    db = np.full(n_dst, -np.inf)
    np.minimum.at(da, dst_of[sel], ma[src_of[sel]])
    np.maximum.at(db, dst_of[sel], mb[src_of[sel]])
    closed = ~np.isfinite(da)
    da[closed] = bs.park_x
    db[closed] = bs.park_x
    if modulating == "lower":
        cp.mlc2_a, cp.mlc2_b = [float(x) for x in da], [float(x) for x in db]
    else:
        cp.mlc2_a, cp.mlc2_b = [float(x) for x in ma], [float(x) for x in mb]
        cp.mlc_a, cp.mlc_b = [float(x) for x in da], [float(x) for x in db]
    cp.jaw_x, cp.jaw_y = dual.field_jaws(model)


def delivered_fluence(bs: BeamSweep, x: np.ndarray, *, dlg_half: float = 0.0) -> np.ndarray:
    """檢查用：控制點之間葉片線性移動時每一列在 x（等中心平面 mm）照到的 MU（有效邊緣，不含穿透）。"""
    times = sample_times(bs)
    out = np.zeros((len(bs.rows), len(x)))
    sub = 20
    for t0, t1 in zip(times, times[1:], strict=False):
        for k in range(sub):
            t = t0 + (t1 - t0) * (k + 0.5) / sub
            a, b = positions(bs, t, dlg_half)
            open_ = (x[None, :] >= (a - dlg_half)[:, None]) & (x[None, :] <= (b + dlg_half)[:, None])
            out += open_ * (t1 - t0) / sub
    for r, row in enumerate(bs.rows):
        if row is None:
            out[r] = 0.0
    return out


def checks(
    delivery: Delivery, *, leaf_speed_mm_s: float, fluence_mode: str, dose_rate_mu_min: float | None = None
) -> list[dict[str, Any]]:  # fmt: skip
    """sliding window 的可照射性：葉片最快的速度（最大劑量率時 mm／s）、最小間隙、估計照射時間、控制點數。"""
    dr = (dose_rate_mu_min or DOSE_RATE_MU_PER_MIN.get(str(fluence_mode).upper(), 600.0)) / 60.0
    worst_speed, min_gap, total, max_cps = 0.0, math.inf, 0.0, 0
    for b in delivery.beams:
        max_cps = max(max_cps, len(b.control_points))
        beam_time = 0.0
        for c0, c1 in zip(b.control_points, b.control_points[1:], strict=False):
            mu = c1.cumulative_mu - c0.cumulative_mu
            mv = max(float(np.abs(np.subtract(c1.mlc_a, c0.mlc_a)).max()),
                     float(np.abs(np.subtract(c1.mlc_b, c0.mlc_b)).max()))  # fmt: skip
            seconds = max(mu / dr, mv / leaf_speed_mm_s)
            beam_time += seconds
            if mu > 0:
                worst_speed = max(worst_speed, mv / (mu / dr))
        # 最小間隙只看會動的葉片對（停著、關在射野外的不算）
        A = np.asarray([c.mlc_a for c in b.control_points])
        B = np.asarray([c.mlc_b for c in b.control_points])
        moving = np.any(np.abs(np.diff(A, axis=0)) > 1e-6, axis=0) | np.any(np.abs(np.diff(B, axis=0)) > 1e-6, axis=0)
        if np.any(moving):
            min_gap = min(min_gap, float((B - A)[:, moving].min()))
        total += beam_time
    return [
        {"check": "leaf_speed_mm_s", "ok": worst_speed <= leaf_speed_mm_s * 1.02, "detail": round(worst_speed, 1)},
        {"check": "min_gap", "ok": min_gap >= MIN_GAP_MM - 1e-6,
         "detail": round(min_gap, 2) if min_gap < math.inf else None},
        {"check": "control_points", "ok": max_cps <= MAX_CONTROL_POINTS, "detail": max_cps},
        {"check": "delivery_time_s", "ok": True, "detail": round(total, 1)},
    ]
