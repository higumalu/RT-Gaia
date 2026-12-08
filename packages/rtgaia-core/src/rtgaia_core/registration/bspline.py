"""三次 B-spline 自由形變（FFD），GPU／CPU 同一份；相似度 `mi`（不同模態：CT–MR、CT–CBCT）、`lncc`（局部互相關，
CBCT 的 HU 偏差、MR 的不均勻都不怕）、`mse`（同模態同刻度）。

* 位移 u(x) ＝ Σ_c C_c β₃(x／h − c)：每一軸是一個 (體素 × 控制點) 的 1D 矩陣，三軸是張量積
  —— 正向（控制點 → 稠密場）與伴隨（稠密的梯度 → 控制點）都是三次 tensordot（cuBLAS，確定），不用 atomic。
* 每一層、每一趟（pass）各是一個 B-spline，跟之前的變換**合成**：φ ← φ ∘ (x ＋ u)。每一趟的控制點係數限制在
  ±`bound` × h（Choi & Lee 2000：三次 B-spline 每個分量 < 0.40 h 時保證一對一）→ 合成後也不摺疊。
* 正則化：彎曲能量 ∫ Σ (∂²u／∂a∂b)²（在 h／2 間隔的點上解析算，B-spline 的二階導數矩陣），權重 `bending`。
* 最佳化：L-BFGS-B（SciPy；目標值與梯度在 GPU 上算，控制點很少，來回搬很便宜）。
* 多解析度：縮 4／2／1 倍、控制點間距 `control_mm`，每層 `passes` 趟、每趟最多 `iterations` 次。
"""

from __future__ import annotations

import math
import time
from typing import Any

import numpy as np

from . import _field as fld
from ._backend import Backend
from ._metrics import MSE, MattesMI, lncc, robust_range

DEFAULTS: dict[str, Any] = {
    "metric": "mi",
    "shrink": (4, 2, 1),
    "control_mm": (40.0, 20.0, 10.0),
    "passes": (2, 1, 1),
    "iterations": (60, 60, 40),
    "bending": 100.0,
    "bound": 0.38,
    "bins": 48,
    "lncc_sigma_mm": 5.0,
    "max_samples": 2_000_000,
    "clamp": None,
    "mask_metric": True,
}
METRICS = ("mi", "lncc", "mse")
SEED = 20261022


def _beta(t: np.ndarray, deriv: int) -> np.ndarray:
    """三次 B-spline β₃(t) 與它的一、二階導數。"""
    a = np.abs(t)
    out = np.zeros_like(t)
    if deriv == 0:
        m1 = a < 1
        m2 = (a >= 1) & (a < 2)
        out[m1] = 2.0 / 3.0 - a[m1] ** 2 + 0.5 * a[m1] ** 3
        out[m2] = (2.0 - a[m2]) ** 3 / 6.0
    elif deriv == 1:
        sgn = np.sign(t)
        m1 = a < 1
        m2 = (a >= 1) & (a < 2)
        out[m1] = sgn[m1] * (-2.0 * a[m1] + 1.5 * a[m1] ** 2)
        out[m2] = sgn[m2] * (-0.5 * (2.0 - a[m2]) ** 2)
    else:
        m1 = a < 1
        m2 = (a >= 1) & (a < 2)
        out[m1] = -2.0 + 3.0 * a[m1]
        out[m2] = 2.0 - a[m2]
    return out


def _bmat(pos_mm: np.ndarray, n_ctrl: int, h: float, deriv: int = 0) -> np.ndarray:
    """(點數, 控制點數)：控制點 c 在 (c − 1)·h（mm，相對這一軸的第一個體素）。"""
    t = pos_mm[:, None] / h - (np.arange(n_ctrl)[None, :] - 1.0)
    return (_beta(t, deriv) / h**deriv).astype(np.float32)


def _tp(b: Backend, c: Any, mz: Any, my: Any, mx: Any) -> Any:
    """張量積（最前面一軸是分量，一起算）：out[n, a, b, e] ＝ Σ mz[a, i] my[b, j] mx[e, k] c[n, i, j, k]。"""
    xp = b.xp
    t = c @ mx.T  # (n, i, j, e)
    t = xp.swapaxes(xp.swapaxes(t, -1, -2) @ my.T, -1, -2)  # (n, i, b, e)
    t = xp.moveaxis(xp.moveaxis(t, 1, -1) @ mz.T, -1, 1)  # (n, a, b, e)
    return xp.ascontiguousarray(t)


class _Spline:
    def __init__(self, b: Backend, shape: tuple[int, ...], sp: np.ndarray, h: float):
        self.b, self.h = b, float(h)
        self.n_ctrl = tuple(int(math.ceil((n - 1) * s / h)) + 3 for n, s in zip(shape, sp, strict=True))
        dense = [_bmat(np.arange(n) * s, nc, h) for n, s, nc in zip(shape, sp, self.n_ctrl, strict=True)]
        self.dense = [b.asarray(m) for m in dense]
        self.dense_t = [b.asarray(np.ascontiguousarray(m.T)) for m in dense]
        # 彎曲能量 ＝ Σ_項 w ‖(Mz ⊗ My ⊗ Mx) C‖²／點數（點：每一軸間隔 h／2；M 是 B-spline 的 0／1／2 階導數矩陣）
        # ＝ 二次式 ⟨C, Σ_項 w (MzᵀMz ⊗ MyᵀMy ⊗ MxᵀMx) C⟩：每一項只要控制點大小的 Gram 矩陣
        mats = []
        for n, s, nc in zip(shape, sp, self.n_ctrl, strict=True):
            ext = (n - 1) * s
            pos = np.linspace(0.0, ext, max(2, int(math.ceil(ext / (0.5 * h))) + 1))
            mats.append([_bmat(pos, nc, h, d).astype(np.float64) for d in range(3)])
        points = float(np.prod([m[0].shape[0] for m in mats]))
        # (z 階數, y 階數, x 階數, 權重)
        terms = [(2, 0, 0, 1.0), (0, 2, 0, 1.0), (0, 0, 2, 1.0), (1, 1, 0, 2.0), (1, 0, 1, 2.0), (0, 1, 1, 2.0)]
        self.bend_terms = [
            (w / points, *[b.asarray(mats[ax][o].T @ mats[ax][o]) for ax, o in enumerate((oz, oy, ox))])
            for oz, oy, ox, w in terms
        ]  # fmt: skip

    def field(self, c: Any) -> Any:
        return _tp(self.b, c, *self.dense)

    def adjoint(self, g: Any) -> Any:
        return _tp(self.b, g, *self.dense_t)

    def bending(self, c: Any) -> tuple[float, Any]:
        grad = None
        for w, gz, gy, gx in self.bend_terms:
            t = (2.0 * w) * _tp(self.b, c, gz, gy, gx)
            grad = t if grad is None else grad + t
        assert grad is not None
        return 0.5 * float((c * grad).sum(dtype=self.b.xp.float64)), grad


class _Objective:
    """一趟的目標函數：S(F, W(x ＋ u_C(x))) ＋ λ·彎曲能量。"""

    def __init__(self, b: Backend, f: Any, w: Any, region: Any, sp: np.ndarray, spline: _Spline, p: dict[str, Any],
                 m_range: tuple[float, float] | None):  # fmt: skip
        xp = b.xp
        self.b, self.f, self.w, self.sp, self.spline, self.p = b, f, w, sp, spline, p
        self.base = fld.base_coords(b, f.shape)
        self.spv = xp.asarray(sp, dtype=xp.float32).reshape(3, 1, 1, 1)
        self.gw = fld.forward_diffs(b, w, sp)
        self.metric = p["metric"]
        self.region = region if region is not None else xp.ones(f.shape, dtype=xp.float32)
        self.fstats: dict[str, Any] = {}
        self.evaluations = 0
        if self.metric == "mi":
            flat = np.flatnonzero(b.numpy(self.region) > 0)
            if flat.size > int(p["max_samples"]):
                flat = np.sort(np.random.default_rng(SEED).choice(flat, size=int(p["max_samples"]), replace=False))
            self.idx = b.asarray(flat, dtype=np.int64)
            fv = f.ravel()[self.idx]
            assert m_range is not None
            self.mi = MattesMI(b, fv, int(p["bins"]), robust_range(b, fv), m_range)
            self.ones = xp.ones(fv.shape, dtype=xp.float32)
        elif self.metric == "mse":
            sel = self.region > 0
            d0 = (w - f)[sel]
            self.mse = MSE(b, f[sel], scale=max(float((d0 * d0).mean()), 1e-6))  # 起點的 MSE ＝ 1
        self.sigma_vox = [float(p["lncc_sigma_mm"]) / float(s) for s in sp]

    def similarity(self, wu: Any) -> tuple[float, Any]:
        xp = self.b.xp
        if self.metric == "mi":
            s, g = self.mi.value_grad(wu.ravel()[self.idx], self.ones)
            dense = xp.zeros(wu.size, dtype=xp.float32)
            dense[self.idx] = g
            return s, dense.reshape(wu.shape)
        if self.metric == "mse":
            sel = self.region > 0
            s, g = self.mse.value_grad(wu[sel], xp.ones(int(sel.sum()), dtype=xp.float32))
            dense = xp.zeros(wu.shape, dtype=xp.float32)
            dense[sel] = g
            return s, dense
        return lncc(self.b, self.f, wu, self.region, self.sigma_vox, self.fstats)

    def __call__(self, x: np.ndarray) -> tuple[float, np.ndarray]:
        b = self.b
        self.evaluations += 1
        c = b.asarray(x.reshape((3, *self.spline.n_ctrl)))
        u = self.spline.field(c)
        coords = self.base + u / self.spv
        wu = b.ndi.map_coordinates(self.w, coords, order=1, mode="nearest")
        s, dsdw = self.similarity(wu)
        g = fld.linear_gradient_at(b, self.gw, coords)
        grad = self.spline.adjoint(g * dsdw)
        lam = float(self.p["bending"])
        if lam > 0:
            e, ge = self.spline.bending(c)
            s += lam * e
            grad = grad + lam * ge
        return float(s), b.numpy(grad).astype(np.float64).ravel()

    def similarity_only(self, u: Any) -> float:
        wu = self.b.ndi.map_coordinates(self.w, self.base + u / self.spv, order=1, mode="nearest")
        return float(self.similarity(wu)[0])


def run(b: Backend, fixed: np.ndarray, moving: np.ndarray, grid: Any, region: np.ndarray | None,
        params: dict[str, Any], progress: Any = None) -> tuple[Any, int, list[dict[str, Any]]]:  # fmt: skip
    from scipy.optimize import minimize

    xp = b.xp
    p = params
    if p["metric"] not in METRICS:
        raise ValueError(f"metric 要是 {'、'.join(METRICS)}（收到 {p['metric']}）")
    sp = fld.spacing_kji(grid)
    f_full, m_full = b.asarray(fixed), b.asarray(moving)
    if p.get("clamp"):
        lo, hi = p["clamp"]
        f_full, m_full = xp.clip(f_full, lo, hi), xp.clip(m_full, lo, hi)
    r_full = b.asarray(region, dtype=np.float32) if region is not None and p.get("mask_metric") else None
    if p["metric"] == "lncc":
        # 局部變異數 ＝ G*(f²) − (G*f)²：HU 的平方在單精度下相減會失去精度 → 先標準化（LNCC 對線性變換不變）
        f_full = (f_full - float(f_full.mean())) / max(float(f_full.std()), 1e-6)
        m_full = (m_full - float(m_full.mean())) / max(float(m_full.std()), 1e-6)
    m_range = robust_range(b, m_full) if p["metric"] == "mi" else None
    if m_range is not None:
        m_full = xp.clip(m_full, *m_range)
    shape = tuple(fixed.shape)
    shrinks = list(p["shrink"])
    n_lv = len(shrinks)

    def per_level(key: str, li: int) -> Any:
        v = p[key]
        return v[min(li, len(v) - 1)] if isinstance(v, list | tuple) else v

    total_passes = sum(int(per_level("passes", li)) for li in range(n_lv))
    s = None
    prev: fld.Level | None = None
    history: list[dict[str, Any]] = []
    n_iter = 0
    done = 0
    for li, shrink in enumerate(shrinks):
        lv = fld.make_level(shape, sp, int(shrink))
        f_l = fld.downsample(b, f_full, lv)
        m_l = fld.downsample(b, m_full, lv)
        r_l = fld.downsample_mask(b, r_full, lv) if r_full is not None else None
        base = fld.base_coords(b, lv.shape)
        if s is None or prev is None:
            s = xp.zeros((3, *lv.shape), dtype=xp.float32)
        else:
            s = fld.upsample_field(b, s, prev, lv)
        h = float(per_level("control_mm", li))
        spline = _Spline(b, lv.shape, lv.spacing, h)
        bound = float(p["bound"]) * h
        for _pass in range(int(per_level("passes", li))):
            t0 = time.time()
            w = fld.sample(b, m_l, s, lv.spacing, order=1, mode="nearest", base=base)
            obj = _Objective(b, f_l, w, r_l, lv.spacing, spline, p, m_range)
            x0 = np.zeros(3 * int(np.prod(spline.n_ctrl)), dtype=np.float64)
            before = obj.similarity_only(xp.zeros((3, *lv.shape), dtype=xp.float32))
            n_it = int(per_level("iterations", li))
            # 參數尺度：L-BFGS 的第一步是參數空間的單位長度 —— 幾千個控制點時每一點只動千分之一 mm，目標函數的
            # 變化比單精度的雜訊還小、線搜尋就停了。以 x ＝ 控制點係數 ÷ k 優化，單位步長 ≈ 每一點 0.1 h
            k = 0.1 * h * float(np.sqrt(x0.size))

            def scaled(x: np.ndarray, obj: _Objective = obj, k: float = k) -> tuple[float, np.ndarray]:
                v, g = obj(x * k)
                return v, g * k

            res = minimize(scaled, x0, jac=True, method="L-BFGS-B", bounds=[(-bound / k, bound / k)] * x0.size,
                           options={"maxiter": n_it, "maxfun": 3 * n_it, "maxcor": 10, "ftol": 1e-10, "gtol": 1e-12})
            e = spline.field(b.asarray((res.x * k).reshape((3, *spline.n_ctrl))))
            after = obj.similarity_only(e)
            s = fld.compose(b, s, e.astype(xp.float32), lv.spacing, base)
            n_iter += int(res.nit)
            done += 1
            history.append({"shrink": int(shrink), "control_mm": h, "iterations": int(res.nit),
                            "evaluations": obj.evaluations, "metric_before": round(before, 5),
                            "metric_after": round(after, 5), "stop": str(res.message),
                            "seconds": round(time.time() - t0, 3)})  # fmt: skip
            if progress is not None:
                progress(min(0.99, done / total_passes), f"B-spline level {li + 1}/{n_lv}")
        prev = lv
    assert s is not None and prev is not None
    full = fld.Level((1, 1, 1), shape, sp)  # type: ignore[arg-type]
    return fld.upsample_field(b, s, prev, full), n_iter, history
