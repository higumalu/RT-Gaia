"""位移場與影像的共用運算（GPU／CPU 同一份）。

內部的位移場：(3, z, y, x) 的 float32，**沿索引軸的 mm**，分量順序 (k, j, i)（跟陣列的軸一樣）——
索引位移 ＝ 分量 ÷ 那一軸的間距。對外的 DVF 是 (z, y, x, 3) 的世界座標 (x, y, z) 分量：世界 ＝ D · (i, j, k) 分量。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

import numpy as np

from ._backend import Backend


def spacing_kji(grid: Any) -> np.ndarray:
    return np.asarray(grid.spacing, dtype=np.float64)[::-1].copy()


def to_axis(b: Backend, dvf: np.ndarray, grid: Any) -> Any:
    """世界 DVF (z, y, x, 3) → 內部場 (3, z, y, x)。"""
    d = np.asarray(grid.direction, dtype=np.float64).reshape(3, 3)
    a = b.asarray(dvf)
    dt = b.asarray(d.T)  # 世界 → (i, j, k) 分量
    ijk = b.xp.tensordot(dt, b.xp.moveaxis(a, -1, 0), axes=([1], [0]))
    return b.xp.ascontiguousarray(ijk[::-1]).astype(b.xp.float32)


def to_world(b: Backend, field: Any, grid: Any) -> np.ndarray:
    """內部場 (3, z, y, x) → 世界 DVF (z, y, x, 3) float32（numpy）。"""
    d = b.asarray(np.asarray(grid.direction, dtype=np.float64).reshape(3, 3))
    w = b.xp.tensordot(d, field[::-1], axes=([1], [0]))
    return np.ascontiguousarray(b.numpy(b.xp.moveaxis(w, 0, -1)), dtype=np.float32)


@dataclass
class Level:
    factors: tuple[int, int, int]
    """每一軸（k, j, i）縮小的倍數。"""
    shape: tuple[int, int, int]
    spacing: np.ndarray
    """(k, j, i) mm。"""


def level_factors(shape: tuple[int, ...], sp: np.ndarray, shrink: int, min_voxels: int = 8) -> tuple[int, int, int]:
    """縮小倍數：以最小間距為準（3 mm 層厚、1 mm 像素時 z 縮得少）；縮完每一軸至少 `min_voxels` 格。"""
    out = []
    for n, s in zip(shape, sp, strict=True):
        f = max(1, int(round(shrink * float(sp.min()) / float(s))))
        while f > 1 and math.ceil(n / f) < min_voxels:
            f -= 1
        out.append(f)
    return (out[0], out[1], out[2])


def make_level(shape: tuple[int, ...], sp: np.ndarray, shrink: int) -> Level:
    f = level_factors(shape, sp, shrink)
    return Level(f, tuple(math.ceil(n / k) for n, k in zip(shape, f, strict=True)), sp * np.asarray(f))  # type: ignore[arg-type]


def downsample(b: Backend, img: Any, lv: Level, *, smooth: bool = True) -> Any:
    """高斯平滑（σ ＝ 0.5 × 倍數，體素）後每 f 格取一格：第 n 格 ＝ 原本的第 n·f 格（原點不變）。"""
    if lv.factors == (1, 1, 1):
        return img
    a = img
    if smooth:
        a = b.ndi.gaussian_filter(img, [0.5 * f if f > 1 else 0.0 for f in lv.factors], mode="nearest")
    fk, fj, fi = lv.factors
    return b.xp.ascontiguousarray(a[::fk, ::fj, ::fi])


def downsample_mask(b: Backend, mask: Any, lv: Level) -> Any:
    fk, fj, fi = lv.factors
    return b.xp.ascontiguousarray(mask[::fk, ::fj, ::fi])


def upsample_field(b: Backend, field: Any, src: Level, dst: Level) -> Any:
    """粗的層的場 → 細的層（線性內插；分量是 mm，不用縮放）。"""
    if src.factors == dst.factors and src.shape == dst.shape:
        return field
    xp = b.xp
    ratio = [d / s for d, s in zip(dst.factors, src.factors, strict=True)]
    axes = [xp.arange(n, dtype=xp.float32) * r for n, r in zip(dst.shape, ratio, strict=True)]
    coords = xp.stack(xp.meshgrid(*axes, indexing="ij"))
    return xp.stack([b.ndi.map_coordinates(field[c], coords, order=1, mode="nearest") for c in range(3)])


def base_coords(b: Backend, shape: tuple[int, ...]) -> Any:
    return b.xp.indices(shape, dtype=b.xp.float32)


def sample(b: Backend, img: Any, field: Any, sp: np.ndarray, *, order: int = 1, cval: float = 0.0,
           mode: str = "constant", base: Any = None) -> Any:  # fmt: skip
    """img(x ＋ u(x))（同一個網格）。"""
    xp = b.xp
    if base is None:
        base = base_coords(b, img.shape)
    coords = base + field / xp.asarray(sp, dtype=xp.float32).reshape(3, 1, 1, 1)
    return b.ndi.map_coordinates(img, coords, order=order, mode=mode, cval=cval, prefilter=order > 1)


def compose(b: Backend, s: Any, e: Any, sp: np.ndarray, base: Any = None) -> Any:
    """φ ＝ (x ＋ s) ∘ (x ＋ e)：新的場 ＝ e ＋ s(x ＋ e(x))。"""
    if base is None:
        base = base_coords(b, s.shape[1:])
    coords = base + e / b.xp.asarray(sp, dtype=b.xp.float32).reshape(3, 1, 1, 1)
    return e + b.xp.stack([b.ndi.map_coordinates(s[c], coords, order=1, mode="nearest") for c in range(3)])


def exp_field(b: Backend, v: Any, sp: np.ndarray, base: Any = None) -> Any:
    """速度場的指數（scaling and squaring）：先除到最大位移 ≤ 0.5 體素，再自己跟自己合成 N 次。"""
    xp = b.xp
    vox = v / xp.asarray(sp, dtype=xp.float32).reshape(3, 1, 1, 1)
    mx = float(xp.sqrt((vox * vox).sum(axis=0)).max())
    n = max(0, int(math.ceil(math.log2(mx / 0.5)))) if mx > 0.5 else 0
    e = v / float(2**n)
    for _ in range(n):
        e = compose(b, e, e, sp, base)
    return e


def smooth_field(b: Backend, field: Any, sigma_vox: float) -> Any:
    if sigma_vox <= 0:
        return field
    return b.xp.stack([b.ndi.gaussian_filter(field[c], sigma_vox, mode="nearest") for c in range(3)])


def gradient(b: Backend, img: Any, sp: np.ndarray) -> Any:
    """(3, z, y, x)：沿 (k, j, i) 軸每 mm 的變化（中央差分）。"""
    return b.xp.stack(b.xp.gradient(img, *[float(s) for s in sp]))


def forward_diffs(b: Backend, img: Any, sp: np.ndarray) -> Any:
    """(3, z, y, x)：沿 (k, j, i) 軸的前向差分 ÷ 間距（最後一格 0）。配 `linear_gradient_at` 用。"""
    xp = b.xp
    out = xp.zeros((3, *img.shape), dtype=xp.float32)
    out[0, :-1] = (img[1:] - img[:-1]) / float(sp[0])
    out[1, :, :-1] = (img[:, 1:] - img[:, :-1]) / float(sp[1])
    out[2, :, :, :-1] = (img[:, :, 1:] - img[:, :, :-1]) / float(sp[2])
    return out


def linear_gradient_at(b: Backend, diffs: Any, coords: Any) -> Any:
    """三線性內插函數在 `coords` 的精確梯度（每 mm）：沿 a 軸的導數 ＝ 那一格的前向差分在其他兩軸的雙線性內插
    —— 跟 order=1 的取樣值一致，L-BFGS 的線搜尋才不會被不一致的梯度卡住。"""
    xp = b.xp
    out = []
    for a in range(3):
        c = coords.copy()
        c[a] = xp.floor(xp.clip(coords[a], 0.0, float(diffs.shape[1 + a] - 2)))
        out.append(b.ndi.map_coordinates(diffs[a], c, order=1, mode="nearest"))
    return xp.stack(out)


def jacobian_det(b: Backend, field: Any, sp: np.ndarray) -> Any:
    """det(I ＋ ∇u)（索引軸座標；方向矩陣正交 → 跟世界座標的一樣）。"""
    xp = b.xp
    g = [xp.gradient(field[a], *[float(s) for s in sp]) for a in range(3)]  # g[a][c] ＝ ∂u_a／∂c
    m = [[g[a][c] + (1.0 if a == c else 0.0) for c in range(3)] for a in range(3)]
    return (m[0][0] * (m[1][1] * m[2][2] - m[1][2] * m[2][1])
            - m[0][1] * (m[1][0] * m[2][2] - m[1][2] * m[2][0])
            + m[0][2] * (m[1][0] * m[2][1] - m[1][1] * m[2][0]))  # fmt: skip


def invert_field(b: Backend, u: Any, sp: np.ndarray, iterations: int, order: int = 3, tol_mm: float = 1e-4) -> Any:
    """反變換 v：v(y) ＝ −u(y ＋ v(y))（固定點迭代，每一點的變化都 < `tol_mm` 就停；最多 `iterations` 次）。
    u 在格點之間用三次 B-spline 內插（`order`）：線性內插的誤差（≈ h²／8 · u″）會直接留在 v 的格點值裡；三次時
    格點上的 v 幾乎是精確的反變換，往返的誤差只剩使用端內插 v 的誤差。三次內插貴（CPU 上約線性的 3 倍）→ 先用
    線性迭代到差 0.01 mm 以內，再用三次修到 `tol_mm`。網格外沿用邊界的位移。"""
    xp = b.xp
    shape = u.shape[1:]
    base = base_coords(b, shape)
    spv = xp.asarray(sp, dtype=xp.float32).reshape(3, 1, 1, 1)
    hi = xp.asarray([n - 1 for n in shape], dtype=xp.float32).reshape(3, 1, 1, 1)
    stages = [(1, max(tol_mm, 0.01), list(u))]
    if order > 1:
        stages.append((order, tol_mm, [b.ndi.spline_filter(u[c], order=order, mode="nearest") for c in range(3)]))
    v = -u
    done = 0
    for o, tol, src in stages:
        while done < iterations:
            coords = xp.clip(base + v / spv, 0.0, hi)
            new = -xp.stack([b.ndi.map_coordinates(src[c], coords, order=o, mode="nearest", prefilter=False)
                             for c in range(3)]).astype(xp.float32)  # fmt: skip
            change = float(xp.abs(new - v).max()) if v.size else 0.0
            v = new
            done += 1
            if change < tol:
                break
    return v
