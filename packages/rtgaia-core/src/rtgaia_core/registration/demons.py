"""Diffeomorphic demons（Vercauteren 2009），GPU／CPU 同一份；同模態（CT–CT、直方圖對齊後的 CBCT–CT）。

每一層、每一次迭代：
1. W ＝ M ∘ φ（φ(x) ＝ x ＋ s(x)），差 d ＝ F − W；
2. 對稱（ESM）的力：g ＝ (∇F ＋ ∇W)／2，更新 u ＝ d·g／(|g|² ＋ d²／K)，K ＝ 這一層間距平方的平均
   （Thirion：|u| ≤ √K／2）；再限制 |u| ≤ `max_step_voxels` 體素；`sigma_fluid` > 0 時先平滑 u；
3. φ ← φ ∘ exp(u)（scaling and squaring → 每一步都可逆）；
4. 平滑 s（高斯 `sigma_diff` 體素，擴散型正則化）。
多解析度縮 4／2／1 倍，每層 `iterations` 次。`mask_metric` 時力只在比對區域裡。
"""

from __future__ import annotations

import time
from typing import Any

import numpy as np

from . import _field as fld
from ._backend import Backend

DEFAULTS: dict[str, Any] = {
    "shrink": (4, 2, 1),
    "iterations": (80, 50, 25),
    "sigma_diff": 1.5,
    "sigma_fluid": 0.0,
    "max_step_voxels": 2.0,
    "clamp": (-1000.0, 2000.0),
    "mask_metric": True,
}


def run(b: Backend, fixed: np.ndarray, moving: np.ndarray, grid: Any, region: np.ndarray | None,
        params: dict[str, Any], progress: Any = None) -> tuple[Any, int, list[dict[str, Any]]]:  # fmt: skip
    """回 (內部場 (3, z, y, x), 總迭代數, 每層紀錄)。"""
    xp = b.xp
    p = params
    sp = fld.spacing_kji(grid)
    lo, hi = p["clamp"] if p.get("clamp") else (-np.inf, np.inf)
    f_full = xp.clip(b.asarray(fixed), lo, hi)
    m_full = xp.clip(b.asarray(moving), lo, hi)
    r_full = b.asarray(region, dtype=np.float32) if region is not None and p.get("mask_metric") else None
    shape = tuple(fixed.shape)
    shrinks = list(p["shrink"])
    it_p = p["iterations"]
    iters = [int(v) for v in it_p] if isinstance(it_p, list | tuple) else [int(it_p)] * len(shrinks)
    total = max(1, sum(iters))
    done = 0
    s = None
    prev: fld.Level | None = None
    history: list[dict[str, Any]] = []
    n_iter = 0
    for li, shrink in enumerate(shrinks):
        t0 = time.time()
        lv = fld.make_level(shape, sp, int(shrink))
        f_l = fld.downsample(b, f_full, lv)
        m_l = fld.downsample(b, m_full, lv)
        r_l = fld.downsample_mask(b, r_full, lv) if r_full is not None else None
        spl = lv.spacing
        spv = xp.asarray(spl, dtype=xp.float32).reshape(3, 1, 1, 1)
        base = fld.base_coords(b, lv.shape)
        if s is None or prev is None:
            s = xp.zeros((3, *lv.shape), dtype=xp.float32)
        else:
            s = fld.upsample_field(b, s, prev, lv)
        gf = fld.gradient(b, f_l, spl)
        k_norm = float(np.mean(spl**2))
        max_step = float(p["max_step_voxels"])
        mse: list[float] = []
        n = int(iters[li]) if li < len(iters) else int(iters[-1])
        for it in range(n):
            w = fld.sample(b, m_l, s, spl, order=1, mode="nearest", base=base)
            d = f_l - w
            g = 0.5 * (gf + fld.gradient(b, w, spl))
            denom = (g * g).sum(axis=0) + d * d / k_norm
            scale = xp.where(denom > 1e-9, d / xp.maximum(denom, 1e-9), 0.0)
            if r_l is not None:
                scale = scale * r_l
            u = g * scale
            if max_step > 0:
                lv_len = xp.sqrt(((u / spv) ** 2).sum(axis=0))
                u = u * xp.where(lv_len > max_step, max_step / xp.maximum(lv_len, 1e-9), 1.0)
            if float(p.get("sigma_fluid") or 0.0) > 0:
                u = fld.smooth_field(b, u, float(p["sigma_fluid"]))
            s = fld.compose(b, s, fld.exp_field(b, u.astype(xp.float32), spl, base), spl, base)
            s = fld.smooth_field(b, s, float(p["sigma_diff"])).astype(xp.float32)
            if it % 5 == 0 or it == n - 1:
                dd = d * d
                if r_l is not None:
                    mse.append(float((dd * r_l).sum()) / max(float(r_l.sum()), 1.0))
                else:
                    mse.append(float(dd.mean()))
            done += 1
            if progress is not None and (it % 5 == 0 or it == n - 1):
                progress(min(0.99, done / total), f"demons level {li + 1}/{len(shrinks)}")
        n_iter += n
        history.append({"shrink": int(shrink), "iterations": n, "mse": [round(v, 2) for v in mse],
                        "seconds": round(time.time() - t0, 3)})  # fmt: skip
        prev = lv
    assert s is not None and prev is not None
    full = fld.Level((1, 1, 1), shape, sp)  # type: ignore[arg-type]
    s = fld.upsample_field(b, s, prev, full)
    return s, n_iter, history
