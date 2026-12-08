"""相似度與它對 moving 強度的導數（GPU／CPU 同一份）。全部是「越小越好」：S ＝ −MI、−NCC、MSE、−LNCC。

* `MattesMI`：Mattes 互資訊。fixed 用 0 階（直接分 bin）、moving 用三次 B-spline 的 Parzen 窗，所以 S 對 moving
  強度可微：dS／dm_s ＝ −(1／N) Σ_κ log(p(ι_s, κ)／p_M(κ)) · β₃′(κ − m̃_s)／Δm（fixed 的邊際不隨參數變）。
* `NCC`：整體的正規化互相關；`MSE`：均方差。
* `lncc`：局部（高斯窗）互相關平方 CC ＝ σ_fm²／(σ_f² σ_m²) 的平均（ANTs 的 CC），導數用四次高斯濾波解析算出。
"""

from __future__ import annotations

from typing import Any

import numpy as np

from ._backend import Backend

EPS = 1e-12


def robust_range(b: Backend, values: Any, lo_pct: float = 0.1, hi_pct: float = 99.9) -> tuple[float, float]:
    xp = b.xp
    v = values.ravel()
    if v.size > 2_000_000:  # 分位數只要近似：固定間隔取樣
        v = v[:: int(v.size // 2_000_000) + 1]
    lo, hi = (float(x) for x in xp.percentile(v, xp.asarray([lo_pct, hi_pct], dtype=xp.float64)))
    if not hi > lo:
        hi = lo + 1.0
    return lo, hi


def _bspline3(b: Backend, t: Any) -> tuple[list[Any], list[Any]]:
    """三次 B-spline 的四個權重與對 t 的導數（t ∈ [0, 1)）。"""
    t2, t3 = t * t, t * t * t
    one = 1.0 - t
    w = [one * one * one / 6.0, (3.0 * t3 - 6.0 * t2 + 4.0) / 6.0, (-3.0 * t3 + 3.0 * t2 + 3.0 * t + 1.0) / 6.0,
         t3 / 6.0]  # fmt: skip
    dw = [-one * one / 2.0, (3.0 * t2 - 4.0 * t) / 2.0, (-3.0 * t2 + 2.0 * t + 1.0) / 2.0, t2 / 2.0]
    return w, dw


class MattesMI:
    def __init__(self, b: Backend, f: Any, bins: int, f_range: tuple[float, float], m_range: tuple[float, float]):
        xp = b.xp
        self.b, self.bins = b, int(bins)
        flo, fhi = f_range
        self.mlo, self.mhi = m_range
        df = (fhi - flo) / self.bins
        self.iota = xp.clip(xp.floor((f - flo) / df), 0, self.bins - 1).astype(xp.int32)
        self.dm = (self.mhi - self.mlo) / (self.bins - 3)

    def _parzen(self, m: Any) -> tuple[Any, Any, list[Any], list[Any], Any]:
        xp = self.b.xp
        inside = (m >= self.mlo) & (m <= self.mhi)
        mt = 1.0 + (xp.clip(m, self.mlo, self.mhi) - self.mlo) / self.dm
        mt = xp.clip(mt, 1.0, self.bins - 2.0 - 1e-4)
        fl = xp.floor(mt)
        t = (mt - fl).astype(xp.float32)
        k0 = fl.astype(xp.int32) - 1
        w, dw = _bspline3(self.b, t)
        return k0, t, w, dw, inside

    def _joint(self, k0: Any, w: list[Any], valid: Any) -> Any:
        xp, B = self.b.xp, self.bins
        h = xp.zeros(B * B, dtype=xp.float64)
        row = self.iota * B + k0
        for o in range(4):
            h += self.b.hist_add(B * B, row + o, w[o] * valid)
        return h.reshape(B, B)

    def value(self, m: Any, valid: Any) -> float:
        k0, _t, w, _dw, _in = self._parzen(m)
        return -self._mi(self._joint(k0, w, valid))[0]

    def values(self, m: Any, valid: Any) -> np.ndarray:
        """一批候選一起算：`m`、`valid` 是 (S, N)（每一列一個候選變換）→ (S,) 的 S（一個直方圖、一次歸約）。"""
        xp, B = self.b.xp, self.bins
        n_s = int(m.shape[0])
        k0, _t, w, _dw, _in = self._parzen(m)
        row = self.iota[None, :] * B + k0 + (xp.arange(n_s, dtype=xp.int32) * (B * B))[:, None]
        h = xp.zeros(n_s * B * B, dtype=xp.float64)
        for o in range(4):
            h += self.b.hist_add(n_s * B * B, (row + o).ravel(), (w[o] * valid).ravel())
        h = h.reshape(n_s, B, B)
        total = h.sum(axis=(1, 2))
        p = h / xp.where(total > 0, total, 1.0)[:, None, None]
        pf, pm = p.sum(axis=2), p.sum(axis=1)
        denom = pf[:, :, None] * pm[:, None, :]
        nz = p > 0
        mi = xp.where(nz, p * xp.log(xp.where(nz, p, 1.0) / xp.where(nz, denom, 1.0)), 0.0).sum(axis=(1, 2))
        return -self.b.numpy(xp.where(total > 0, mi, 0.0))

    def _mi(self, h: Any) -> tuple[float, Any, float]:
        xp = self.b.xp
        total = float(h.sum())
        if total <= 0:
            return 0.0, xp.zeros_like(h), 0.0
        p = h / total
        pf, pm = p.sum(axis=1), p.sum(axis=0)
        nz = p > 0
        denom = pf[:, None] * pm[None, :]
        mi = float(xp.where(nz, p * xp.log(xp.where(nz, p, 1.0) / xp.where(nz, denom, 1.0)), 0.0).sum())
        lr = xp.where(nz, xp.log(xp.where(nz, p, 1.0) / xp.where(pm > 0, pm, 1.0)[None, :]), 0.0)
        return mi, lr, total / 2.0**20

    def value_grad(self, m: Any, valid: Any) -> tuple[float, Any]:
        xp, B = self.b.xp, self.bins
        k0, _t, w, dw, inside = self._parzen(m)
        mi, lr, n = self._mi(self._joint(k0, w, valid))
        if n <= 0:
            return 0.0, xp.zeros_like(m)
        flat = lr.astype(xp.float32).ravel()
        row = self.iota * B + k0
        g = xp.zeros(m.shape, dtype=xp.float32)
        for o in range(4):
            g += flat[row + o] * dw[o]
        g *= (-1.0 / (n * self.dm)) * valid * inside
        return -mi, g


class NCC:
    def __init__(self, b: Backend, f: Any):
        self.b, self.f = b, f

    def value_grad(self, m: Any, valid: Any) -> tuple[float, Any]:
        xp = self.b.xp
        n = float(valid.sum(dtype=xp.float64))
        if n < 2:
            return 0.0, xp.zeros_like(m)
        mf = float((self.f * valid).sum(dtype=xp.float64)) / n
        mm = float((m * valid).sum(dtype=xp.float64)) / n
        fh, mh = (self.f - mf) * valid, (m - mm) * valid
        a = float((fh * mh).sum(dtype=xp.float64))
        bb = float((fh * fh).sum(dtype=xp.float64)) + EPS
        c = float((mh * mh).sum(dtype=xp.float64)) + EPS
        ncc = a / np.sqrt(bb * c)
        g = fh / np.sqrt(bb * c) - mh * (a / (np.sqrt(bb) * c**1.5))
        return -ncc, (-g).astype(xp.float32)

    def value(self, m: Any, valid: Any) -> float:
        return self.value_grad(m, valid)[0]

    def values(self, m: Any, valid: Any) -> np.ndarray:
        """(S, N) → (S,)（見 `MattesMI.values`）。"""
        xp = self.b.xp
        v = valid.astype(xp.float64)
        n = v.sum(axis=1)
        safe = xp.maximum(n, 2.0)
        fh = (self.f[None, :] - (self.f[None, :] * v).sum(axis=1, keepdims=True) / safe[:, None]) * v
        mh = (m - (m * v).sum(axis=1, keepdims=True) / safe[:, None]) * v
        a = (fh * mh).sum(axis=1)
        den = xp.sqrt(((fh * fh).sum(axis=1) + EPS) * ((mh * mh).sum(axis=1) + EPS))
        return -self.b.numpy(xp.where(n >= 2, a / den, 0.0))


class MSE:
    def __init__(self, b: Backend, f: Any, scale: float = 1.0):
        self.b, self.f, self.scale = b, f, float(scale)

    def value_grad(self, m: Any, valid: Any) -> tuple[float, Any]:
        xp = self.b.xp
        n = float(valid.sum(dtype=xp.float64))
        if n < 1:
            return 0.0, xp.zeros_like(m)
        d = (m - self.f) * valid
        s = float((d * d).sum(dtype=xp.float64)) / n / self.scale
        return s, (2.0 / (n * self.scale) * d).astype(xp.float32)

    def value(self, m: Any, valid: Any) -> float:
        return self.value_grad(m, valid)[0]

    def values(self, m: Any, valid: Any) -> np.ndarray:
        """(S, N) → (S,)（見 `MattesMI.values`）。"""
        xp = self.b.xp
        v = valid.astype(xp.float64)
        n = v.sum(axis=1)
        d = (m - self.f[None, :]) * v
        s = (d * d).sum(axis=1) / xp.maximum(n, 1.0) / self.scale
        return self.b.numpy(xp.where(n >= 1, s, 0.0))


def lncc(b: Backend, f: Any, m: Any, region: Any, sigma_vox: Any, fstats: dict[str, Any] | None = None,
         eps: float = 1e-3) -> tuple[float, Any]:  # fmt: skip
    """局部互相關（高斯窗、邊界補 0 → 窗是對稱的線性運算，導數精確）。回 (−平均 CC, dS／dm)。
    `fstats`：fixed 的 μ_f、σ_f² 可以重複用（同一層 fixed 不變）。"""
    xp, ndi = b.xp, b.ndi

    def g(a: Any) -> Any:
        return ndi.gaussian_filter(a, sigma_vox, mode="constant", cval=0.0)

    if fstats is None or "mu" not in fstats:
        mu_f = g(f)
        var_f = g(f * f) - mu_f * mu_f
        if fstats is not None:
            fstats.update(mu=mu_f, var=var_f)
    else:
        mu_f, var_f = fstats["mu"], fstats["var"]
    mu_m = g(m)
    var_m = g(m * m) - mu_m * mu_m
    cov = g(f * m) - mu_f * mu_m
    vf, vm = xp.maximum(var_f, 0.0) + eps, xp.maximum(var_m, 0.0) + eps
    cc = cov * cov / (vf * vm)
    n = float(region.sum(dtype=xp.float64))
    if n < 1:
        return 0.0, xp.zeros_like(m)
    value = float((cc * region).sum(dtype=xp.float64)) / n
    a = 2.0 * cov / (vf * vm) * region
    bb = 2.0 * cov * cov / (vf * vm * vm) * region
    grad = f * g(a) - g(a * mu_f) - m * g(bb) + g(bb * mu_m)
    return -value, (-grad / n).astype(xp.float32)
