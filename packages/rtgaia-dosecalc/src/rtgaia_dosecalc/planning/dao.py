"""直接開口最佳化（direct aperture optimization）：葉片序列之後，開口的 MU 與葉片位置一起最佳化。

劑量模型：開口 k 對子射束 j 的覆蓋率 c_jk（0–1，葉片位置的分段線性函數）→ 有效通量 x ＝ C·w，d ＝ A·x ＋ c。
A 是通量最佳化的劑量影響矩陣，c 是修正項（`refresh_correction`：真正的開口劑量 − A·x —— 先用 CCCS 算真正的開口
（穿透、DLG、機頭散射、遠處散射都在），最後用 Monte Carlo）。

變數：每個開口的權重 w ≥ 0、每一列打開的葉片的左位置 a 與開口寬 g ≥ `MIN_GAP_MM`（b ＝ a ＋ g，不會交叉）。
葉片限制在 jaw 的範圍裡。梯度：∂f/∂w ＝ Cᵀ·g_x、∂f/∂a、∂f/∂g 由覆蓋率的導數算（g_x ＝ Aᵀ·∂f/∂d）。
權重低於 `min_mu` 的開口刪掉再解一次（機器的最小 MU）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np

from . import fmo
from . import objectives as ob
from .sequencing import Segment

MIN_GAP_MM = 0.5
DEFAULT_MIN_MU = 1.0
MAX_ITER = 300
PENALTY_WEIGHT = 10.0
MU_COST_CAP = 0.1
"""MU 代價（`Problem.mu_weight`）整個計畫最多是「全部 0 MU」那個計畫目標值的這個比例：代價跟起點的目標值成正比，
起點被硬限制的大違反主導時（C 形 hard：違反是其他項的 4e8 倍）每 MU 的代價大到違反解掉後還在，整個計畫 MU 歸零
最划算 —— 有上限的話「關掉」永遠不會是最好的解。一般病例碰不到上限（第一輪：C 形 easy 14.8 vs 110、
肺癌病例 0.23 vs 230；C 形 hard 1.3e5 vs 110）。"""
MU_COST_MIN_MU = 1.0
"""起點的總 MU 比這個少就不算 MU 代價（代價 ÷ 總 MU，幾乎 0 MU 時每 MU 的代價爆掉、長不回來）。"""


@dataclass
class BeamApertures:
    beam_index: int
    """在 `DoseMatrix.sets` 裡的第幾個射束。"""
    cols: slice
    """這個射束的子射束在 A 的哪幾行。"""
    rows: np.ndarray
    """每個子射束在哪一列葉片。"""
    x0: np.ndarray
    x1: np.ndarray
    segments: list[Segment]
    jaw_x: tuple[float, float]
    jaw_y: tuple[float, float]
    open_rows: np.ndarray
    """這個射束可以打開的葉片列（jaw Y 裡面、有子射束的列）。"""


def _cov_and_grad(a: np.ndarray, b: np.ndarray, rows: np.ndarray, x0: np.ndarray, x1: np.ndarray):  # type: ignore[no-untyped-def]
    aa, bb = a[rows], b[rows]
    w = np.maximum(x1 - x0, 1e-9)
    lo = np.maximum(aa, x0)
    hi = np.minimum(bb, x1)
    c = np.clip((hi - lo) / w, 0.0, 1.0)
    inside = (hi - lo) > 0
    # 單邊包含：葉片剛好在子射束邊界上（sweep 給的位置都在格線上）時也要有導數，不然葉片永遠不動
    da = np.where(inside & (aa >= x0) & (aa < x1), -1.0 / w, 0.0)  # 左葉片往右 → 蓋住的變少
    db = np.where(inside & (bb > x0) & (bb <= x1), 1.0 / w, 0.0)
    return c, da, db


def transmit(
    a: np.ndarray, b: np.ndarray, rows: np.ndarray, x0: np.ndarray, x1: np.ndarray, dlg_half: float, trans: float
):  # type: ignore[no-untyped-def]
    """子射束的相對通量：開口兩側各放大 DLG／2 的覆蓋率 c，關著的部分還有 MLC 的穿透 t → c ＋ t(1 − c)；
    jaw 外面（寬度 0 的子射束）是 0。回 (通量, ∂/∂a, ∂/∂b)。"""
    c, da, db = _cov_and_grad(a - dlg_half, b + dlg_half, rows, x0, x1)
    valid = (x1 - x0) > 1e-9
    f = np.where(valid, c + trans * (1.0 - c), 0.0)
    return f, (1.0 - trans) * da, (1.0 - trans) * db


class Model:
    """把全部射束的開口攤平成一個參數向量（權重、左位置、開口寬）。"""

    dlg_half = 0.0
    trans = 0.0
    """DLG／2 與 MLC 穿透（`with_mlc` 設）：沒設的話開口外面是 0、邊緣是幾何的。"""

    def __init__(self, beams: list[BeamApertures], n_beamlets: int, *, leaves: bool = True) -> None:
        self.beams = beams
        self.n = n_beamlets
        self.leaves = leaves
        self.index: list[tuple[int, int]] = [(bi, k) for bi, b in enumerate(beams) for k in range(len(b.segments))]

    def pack(self) -> np.ndarray:
        w = [self.beams[bi].segments[k].mu for bi, k in self.index]
        if not self.leaves:
            return np.asarray(w, dtype=np.float64)
        pos = []
        for bi, k in self.index:
            b = self.beams[bi]
            s = b.segments[k]
            pos.append(s.a[b.open_rows])
            pos.append(np.maximum(s.b[b.open_rows] - s.a[b.open_rows], MIN_GAP_MM))
        return np.concatenate([np.asarray(w, dtype=np.float64), *pos]) if pos else np.asarray(w, dtype=np.float64)

    def unpack(self, v: np.ndarray) -> None:
        m = len(self.index)
        for i, (bi, k) in enumerate(self.index):
            self.beams[bi].segments[k].mu = float(max(v[i], 0.0))
        if not self.leaves:
            return
        off = m
        for bi, k in self.index:
            b = self.beams[bi]
            s = b.segments[k]
            nr = len(b.open_rows)
            a = v[off : off + nr]
            g = v[off + nr : off + 2 * nr]
            off += 2 * nr
            s.a[b.open_rows] = a
            s.b[b.open_rows] = a + g

    def bounds(self) -> list[tuple[float | None, float | None]]:
        out: list[tuple[float | None, float | None]] = [(0.0, None)] * len(self.index)
        if not self.leaves:
            return out
        for bi, _k in self.index:
            b = self.beams[bi]
            nr = len(b.open_rows)
            out += [(b.jaw_x[0], b.jaw_x[1])] * nr
            out += [(MIN_GAP_MM, b.jaw_x[1] - b.jaw_x[0])] * nr
        return out

    def mu_mask(self) -> np.ndarray:
        """參數裡哪些是開口的 MU（給 MU 代價用）。"""
        m = np.zeros(len(self.pack()), dtype=float)
        m[: len(self.index)] = 1.0
        return m

    def fluence(self) -> np.ndarray:
        x = np.zeros(self.n)
        for b in self.beams:
            sl = np.zeros(b.cols.stop - b.cols.start)
            for s in b.segments:
                c, _da, _db = transmit(s.a, s.b, b.rows, b.x0, b.x1, self.dlg_half, self.trans)
                sl += s.mu * c
            x[b.cols] += sl
        return x

    def grad(self, gx: np.ndarray) -> np.ndarray:
        """g_x（對有效通量的梯度）→ 對參數的梯度。"""
        gw = []
        gpos = []
        for bi, k in self.index:
            b = self.beams[bi]
            s = b.segments[k]
            g = gx[b.cols]
            c, da, db = transmit(s.a, s.b, b.rows, b.x0, b.x1, self.dlg_half, self.trans)
            gw.append(float(g @ c))
            if self.leaves:
                # 每一列：Σ_{這列的子射束} g_j·∂c_j
                ga = np.bincount(b.rows, weights=g * da * s.mu, minlength=len(s.a))
                gb = np.bincount(b.rows, weights=g * db * s.mu, minlength=len(s.a))
                ga_r = ga[b.open_rows]
                gb_r = gb[b.open_rows]
                gpos.append(ga_r + gb_r)  # a 動 → b 跟著動（b ＝ a ＋ g）
                gpos.append(gb_r)
        return np.concatenate([np.asarray(gw), *gpos]) if gpos else np.asarray(gw)


def with_mlc(model: Any, beam_model: dict[str, Any], transmissions: dict[str, float]) -> Any:
    """把射束模型的 DLG 與 MLC 穿透放進開口模型（就地改、回同一個物件）。"""
    name, spec = next(((n, s) for n, s in beam_model["params"]["collimators"].items() if n.startswith("MLC")),
                      (None, None))  # fmt: skip
    if spec is not None:
        model.dlg_half = 0.0 if spec.get("leaf_end") == "rounded" else float(spec.get("dlg_mm") or 0.0) / 2
        model.trans = float(transmissions.get(name, 0.0))
    return model


def optimize(p: fmo.Problem, model: Model, *, max_iter: int = MAX_ITER) -> dict[str, Any]:
    """L-BFGS-B（目標函數跟通量最佳化同一套；硬限制的權重沿用通量最佳化最後的）。"""
    import cupy as cp
    from scipy.optimize import minimize

    At = p.A.T.tocsr()
    penalty = getattr(model, "penalty", None)
    regular = getattr(model, "regularizer", None)
    dose_ref = [0.0]

    def f(v: np.ndarray, scale: float = 1.0) -> tuple[float, np.ndarray]:
        model.unpack(v)
        x = cp.asarray(model.fluence(), dtype=cp.float32)
        d = fmo.dose_of(p, x)
        val, gd, _parts = ob.total(p.terms, d)
        gx = cp.asnumpy(At @ gd + fmo.correction_grad(p, gd)).astype(np.float64)
        g = model.grad(gx)
        val = float(val)
        if regular is not None:
            rv, rg = regular()
            val += rv
            g = g + rg
        if penalty is not None:
            # 機器限制的懲罰（VMAT 的葉片速度）：跟起點的劑量目標同一個量級（`PENALTY_WEIGHT` 倍）
            pv, pg = penalty()
            val += PENALTY_WEIGHT * dose_ref[0] * pv
            g = g + PENALTY_WEIGHT * dose_ref[0] * pg
        if mu_mask is not None and mu0 >= MU_COST_MIN_MU:
            k = min(p.mu_weight * dose_ref[0], MU_COST_CAP * empty) / mu0
            val += k * float(np.dot(v, mu_mask))
            g = g + k * mu_mask
        return val * scale, g * scale

    v0 = model.pack()
    mu_mask = model.mu_mask() if p.mu_weight > 0 and hasattr(model, "mu_mask") else None
    mu0 = float(np.dot(v0, mu_mask)) if mu_mask is not None else 0.0
    empty = 0.0  # 全部 0 MU 的目標值（`MU_COST_CAP`）
    if penalty is not None or mu_mask is not None:
        model.unpack(v0)
        x0 = cp.asarray(model.fluence(), dtype=cp.float32)
        dose_ref[0] = max(float(ob.total(p.terms, fmo.dose_of(p, x0))[0]), 1e-12)
        if mu_mask is not None:
            empty = float(ob.total(p.terms, fmo.dose_of(p, cp.zeros_like(x0)))[0])
    f0, _ = f(v0)
    scale = 1.0 / f0 if f0 > 0 else 1.0
    res = minimize(lambda v: f(v, scale), v0, jac=True, method="L-BFGS-B", bounds=_trusted(model, v0),
                   options={"maxiter": max_iter, "maxcor": 20, "ftol": 1e-12, "gtol": 1e-10})  # fmt: skip
    model.unpack(res.x)
    return {"objective": float(res.fun) / scale, "iterations": int(res.nit)}


TRUST_MU_PER_MM = 0.1
"""信賴區間裡每段 MU 可以變多少：葉片 ± trust mm 時 MU ± 0.1·trust（3 mm → ± 30 %），以那段與平均的較大者為準。"""
TRUST_MIN_MM = 1.0
TRUST_MAX_MM = 40.0
TRUST_SHRINK_RHO = 0.25
TRUST_GROW_RHO = 0.75


def _trusted(model: Any, v0: np.ndarray) -> list[tuple[float | None, float | None]]:
    """參數的範圍；模型有 `trust`（mm）的話再夾在起點附近：葉片 ± trust mm、MU ± `TRUST_MU_PER_MM`·trust。
    修正項只在起點那組開口上讓模型等於真實劑量 —— 一次走太遠，最佳化會跑到模型不準的地方（模型說熱點壓下來了，
    真實的劑量沒有），下一輪的修正再追；範圍由 `TrustRegion` 照每一輪模型準不準調整。"""
    bounds = model.bounds()
    trust = float(getattr(model, "trust", 0.0) or 0.0)
    if trust <= 0:
        return bounds
    mu = model.mu_mask() if hasattr(model, "mu_mask") else np.zeros(len(v0))
    mean_mu = float(v0[mu > 0].mean()) if (mu > 0).any() else 0.0
    if mean_mu <= 0:
        mean_mu = 1.0  # 全部 0 MU 時也要能長回來（不然 MU 的範圍是 (0, 0)、永遠卡住）
    mu_frac = TRUST_MU_PER_MM * trust
    out: list[tuple[float | None, float | None]] = []
    for i, (lo, hi) in enumerate(bounds):
        v = float(v0[i])
        d = mu_frac * max(v, mean_mu) if mu[i] > 0 else trust
        a = v - d if lo is None else max(lo, v - d)
        b = v + d if hi is None else min(hi, v + d)
        out.append((a, max(a, b)))
    return out


@dataclass
class TrustRegion:
    """開口最佳化每一輪的信賴區間（標準的比例規則）：真實的目標函數降了多少 ÷ 模型預估會降多少 ＝ ρ。
    ρ 小（模型在這麼遠的地方不準）→ 範圍減半，真實的反而變差就退回上一組開口；ρ 大而且走到邊界 → 範圍加倍。
    模型準的病例（小靶區、單純的形狀）幾乎不受限制，MU 不會被逼高；大範圍、多靶區時自己收斂到模型準的範圍。"""

    radius: float
    rejected: int = 0
    _start: tuple[np.ndarray, float, float, float] | None = None  # (起點參數, 起點的真實值, 模型預估的值, 走了多遠)

    def judge(self, model: Any, f_true: float) -> bool:
        """這一輪的真實目標值 `f_true` 出來了：調整範圍；回 False ＝ 退回上一組開口（`model` 已經改回去）。"""
        if self._start is None:
            return True
        v0, f0, f_pred, step = self._start
        self._start = None
        predicted, actual = f0 - f_pred, f0 - f_true
        rho = actual / predicted if predicted > 1e-9 * max(abs(f0), 1e-12) else (1.0 if actual >= 0 else -1.0)
        if rho < TRUST_SHRINK_RHO:
            self.radius = max(TRUST_MIN_MM, 0.5 * min(self.radius, max(step, TRUST_MIN_MM)))
            if actual < 0:
                model.unpack(v0)
                self.rejected += 1
                return False
        elif rho > TRUST_GROW_RHO and step >= 0.9 * self.radius:
            self.radius = min(TRUST_MAX_MM, 2.0 * self.radius)
        return True

    def step(self, model: Any, v0: np.ndarray, f0: float, f_pred: float) -> None:
        """這一輪從 `v0`（真實值 `f0`）走到現在的參數，模型預估 `f_pred`。"""
        v = model.pack()
        mu = model.mu_mask() if hasattr(model, "mu_mask") else np.zeros(len(v))
        leaf = mu <= 0
        moved = float(np.abs(v[leaf] - v0[leaf]).max()) if leaf.any() and len(v) == len(v0) else self.radius
        self._start = (v0, f0, f_pred, moved)


def drop_small(model: Model, min_mu: float) -> int:
    """刪掉 MU < min_mu 的開口；回刪了幾個。"""
    n = 0
    for b in model.beams:
        keep = [s for s in b.segments if s.mu >= min_mu]
        n += len(b.segments) - len(keep)
        b.segments = keep
    model.index = [(bi, k) for bi, b in enumerate(model.beams) for k in range(len(b.segments))]
    return n
