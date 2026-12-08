"""MIND demons：不同模態（MR → CT）的形變配準，GPU／CPU 同一份。

demons 比的是強度差，MR 與 CT 的強度沒有對應關係 —— 腦明明沒動也會被拉好幾 mm；B-spline 的互資訊對 6 個剛性參數
有用，但稠密的形變會靠扭曲腦外的東西把互資訊拉高。這裡把強度換成 MIND-SSC 描述子（Heinrich et al., MICCAI 2013）：
每個體素 12 個通道，各是兩個相鄰 patch 的差（÷ 局部的平均差、exp(−d)）。描述子只看邊在哪裡、不看哪邊亮，MR 與 CT
在同一個邊界上一樣，也不受任一邊的增益、偏移影響。做法照 pydicomRT（MIT）的 `metric="mind"`：

每一層、每一次迭代：
1. 位移場先高斯平滑（`sigma_mm`，彈性正則化；第一次不做）；
2. W_c ＝ M_c ∘ (x ＋ s(x))（moving 的描述子只算一次、每次拿來變形，不重算）；d_c ＝ F_c − W_c；
3. 多通道的對稱力：g_c ＝ ∇F_c ＋ ∇W_c，更新 u ＝ 2 Σ d_c g_c ／(Σ|g_c|² ＋ Σd_c²／K)，K ＝ 間距平方的平均 × 0.25
   （單通道時就是 ITK 的 ESM demons，每步 ≤ 半個體素）；
4. s ← s ＋ 平滑（u，1 體素）；更新的均方根 < `rms_stop` mm 就換下一層。
跟 `demons` 不同，整個場一路帶過每一層（不是每層從零估一個修正再合成）：彈性平滑作用在整個形變上，細的層才改得掉
粗的層的錯。描述子的 patch 半徑 1、鄰居距離 2，單位都是這一層的體素。結果不保證可逆（加法更新）；Jacobian 照常報。
"""

from __future__ import annotations

import time
from typing import Any

import numpy as np

from . import _field as fld
from ._backend import PARALLEL_MIN_VOXELS, Backend, chunks, parallel_map, threads

DEFAULTS: dict[str, Any] = {
    "shrink": (4, 2, 1),
    "iterations": (100, 100, 400),
    "sigma_mm": 3.0,
    "update_sigma_voxels": 1.0,
    "rms_stop": 0.02,
    "radius": 1,
    "dilation": 2,
    "mask_metric": True,
}

MIN_SLAB = 8
"""CPU 分塊時每塊至少幾格厚（每塊前後各多算一格）。"""

_SIX = [(1, 0, 0), (-1, 0, 0), (0, 1, 0), (0, -1, 0), (0, 0, 1), (0, 0, -1)]
PAIRS = [(a, c) for i, a in enumerate(_SIX) for c in _SIX[i + 1 :]
         if sum((p - q) ** 2 for p, q in zip(a, c, strict=True)) == 2]  # fmt: skip
"""MIND-SSC 的 12 組比較：六個面鄰居裡彼此距離 √2 的每一對（它們圍成的八面體的每一條邊）；偏移是 (k, j, i)。"""


def _shifted(b: Backend, v: Any, offset: tuple[int, int, int]) -> Any:
    """v 在 x ＋ offset 的值（(k, j, i) 體素；邊界外用邊界值）。"""
    out = v
    for axis, step in enumerate(offset):
        if step:
            n = out.shape[axis]
            idx = b.xp.clip(b.xp.arange(n) + step, 0, n - 1)
            out = b.xp.take(out, idx, axis=axis)
    return out


def descriptor(b: Backend, v: Any, radius: int = 1, dilation: int = 2) -> Any:
    """MIND-SSC：(12, z, y, x) float32。"""
    xp = b.xp
    box = 2 * radius + 1
    chans = []
    for a, c in PAIRS:
        d = _shifted(b, v, tuple(dilation * x for x in a)) - _shifted(b, v, tuple(dilation * x for x in c))
        chans.append(b.ndi.uniform_filter(d * d, size=box, mode="nearest"))
    ssd = xp.stack(chans).astype(xp.float32)
    del chans
    ssd -= ssd.min(axis=0, keepdims=True)
    var = ssd.mean(axis=0, keepdims=True)
    mv = float(var.mean())
    var = xp.clip(var, mv * 1e-3, mv * 1e3) if mv > 0 else xp.ones_like(var)
    return xp.exp(-ssd / var).astype(xp.float32)


def _smooth(b: Backend, field: Any, sigma_vox: Any) -> Any:
    return b.xp.stack([b.ndi.gaussian_filter(field[c], sigma_vox, mode="nearest") for c in range(field.shape[0])])


def _diff(v: np.ndarray, axis: int, h: float, out: np.ndarray) -> np.ndarray:
    """`np.gradient(v, h, axis=axis)`（中央差分、邊界單邊）寫進 `out`，逐位元相同、不另外配置記憶體。"""
    n = v.shape[axis]
    if n < 2:
        out[...] = 0.0
        return out

    def at(s: slice) -> tuple[slice, ...]:
        return tuple(s if d == axis else slice(None) for d in range(v.ndim))

    mid = out[at(slice(1, -1))]
    np.subtract(v[at(slice(2, None))], v[at(slice(None, -2))], out=mid)
    mid /= 2.0 * h
    np.subtract(v[at(slice(1, 2))], v[at(slice(0, 1))], out=out[at(slice(0, 1))])
    out[at(slice(0, 1))] /= h
    np.subtract(v[at(slice(n - 1, n))], v[at(slice(n - 2, n - 1))], out=out[at(slice(n - 1, n))])
    out[at(slice(n - 1, n))] /= h
    return out


def _gradients(f_mind: np.ndarray, spl: np.ndarray) -> np.ndarray:
    """fixed 描述子每個通道的梯度 (3, 通道, z, y, x)（CPU；每一層算一次）。"""
    out = np.empty((3, *f_mind.shape), dtype=np.float32)

    def one(c: int) -> None:
        for a in range(3):
            _diff(f_mind[c], a, float(spl[a]), out[a, c])

    parallel_map(one, range(f_mind.shape[0]))
    return out


def _force_block(f_mind: np.ndarray, g_f: np.ndarray, m_mind: np.ndarray, s: np.ndarray, spl: np.ndarray,
                 k_norm: float, region: np.ndarray | None, axis: int,
                 part: slice) -> tuple[np.ndarray, np.ndarray]:  # fmt: skip
    """`_force` 的 CPU 版、沿 `axis` 的 `part` 這一段：前後多算一格（變形後影像沿那一軸的中央差分要用），結果只回
    這一段。逐點運算跟整個體積一次算的逐位元相同；暫存陣列重複用（瓶頸是記憶體頻寬）。"""
    from scipy import ndimage

    full = f_mind.shape[1:]
    a0, a1 = max(part.start - 1, 0), min(part.stop + 1, full[axis])
    pick = tuple(slice(a0, a1) if d == axis else slice(None) for d in range(3))
    inner = tuple(slice(part.start - a0, part.stop - a0) if d == axis else slice(None) for d in range(3))
    shape = tuple(a1 - a0 if d == axis else n for d, n in enumerate(full))
    spv = np.asarray(spl, dtype=np.float32).reshape(3, 1, 1, 1)
    coords = np.indices(shape, dtype=np.float32)
    coords[axis] += np.float32(a0)
    coords += s[(slice(None), *pick)] / spv
    inside = np.ones(shape, dtype=bool)
    for a in range(3):
        inside &= (coords[a] >= -0.5) & (coords[a] <= full[a] - 1 + 0.5)
    num = np.zeros((3, *shape), dtype=np.float32)
    gg = np.zeros(shape, dtype=np.float32)
    dd = np.zeros(shape, dtype=np.float32)
    w, d, g, tmp = (np.empty(shape, dtype=np.float32) for _ in range(4))
    for c in range(f_mind.shape[0]):
        ndimage.map_coordinates(m_mind[c], coords, output=w, order=1, mode="nearest")
        np.subtract(f_mind[(c, *pick)], w, out=d)
        dd += np.multiply(d, d, out=tmp)
        for a in range(3):
            np.add(g_f[(a, c, *pick)], _diff(w, a, float(spl[a]), g), out=g)
            num[a] += np.multiply(d, g, out=tmp)
            gg += np.multiply(g, g, out=tmp)
    denom = gg + dd / k_norm
    ok = inside & (denom >= 1e-9)
    if region is not None:
        ok &= region[pick] > 0
    scale = np.where(ok, 2.0 / np.maximum(denom, 1e-9), 0.0).astype(np.float32)
    return (num * scale)[(slice(None), *inner)], ok[inner]


_KERNEL_SOURCE = r"""
extern "C" {
__device__ __forceinline__ float lerp_at(const float* v, int nz, int ny, int nx, float z, float y, float x) {
    z = fminf(fmaxf(z, 0.0f), (float)(nz - 1));
    y = fminf(fmaxf(y, 0.0f), (float)(ny - 1));
    x = fminf(fmaxf(x, 0.0f), (float)(nx - 1));
    int z0 = (int)floorf(z), y0 = (int)floorf(y), x0 = (int)floorf(x);
    int z1 = min(z0 + 1, nz - 1), y1 = min(y0 + 1, ny - 1), x1 = min(x0 + 1, nx - 1);
    float tz = z - z0, ty = y - y0, tx = x - x0;
    size_t sy = (size_t)nx, sz = (size_t)ny * nx;
    float c00 = v[z0 * sz + y0 * sy + x0] * (1.0f - tx) + v[z0 * sz + y0 * sy + x1] * tx;
    float c01 = v[z0 * sz + y1 * sy + x0] * (1.0f - tx) + v[z0 * sz + y1 * sy + x1] * tx;
    float c10 = v[z1 * sz + y0 * sy + x0] * (1.0f - tx) + v[z1 * sz + y0 * sy + x1] * tx;
    float c11 = v[z1 * sz + y1 * sy + x0] * (1.0f - tx) + v[z1 * sz + y1 * sy + x1] * tx;
    float c0 = c00 * (1.0f - ty) + c01 * ty, c1 = c10 * (1.0f - ty) + c11 * ty;
    return c0 * (1.0f - tz) + c1 * tz;
}

// moving 的每個通道在 x + s(x) 的值（三線性、邊界外用邊界值）＋ 這一點在不在網格裡
__global__ void mind_warp(const float* m, const float* s, float* w, unsigned char* inside, int nc, int nz, int ny,
                          int nx, float spz, float spy, float spx) {
    size_t n = (size_t)nz * ny * nx;
    size_t v = (size_t)blockIdx.x * blockDim.x + threadIdx.x;
    if (v >= n) return;
    int i = (int)(v % nx), j = (int)((v / nx) % ny), k = (int)(v / ((size_t)nx * ny));
    float z = k + s[v] / spz, y = j + s[n + v] / spy, x = i + s[2 * n + v] / spx;
    inside[v] = (z >= -0.5f && z <= nz - 0.5f && y >= -0.5f && y <= ny - 0.5f && x >= -0.5f && x <= nx - 0.5f);
    for (int c = 0; c < nc; ++c) w[c * n + v] = lerp_at(m + c * n, nz, ny, nx, z, y, x);
}

__device__ __forceinline__ float grad_at(const float* a, size_t v, int idx, int len, size_t stride, float h) {
    if (len < 2) return 0.0f;
    if (idx == 0) return (a[v + stride] - a[v]) / h;
    if (idx == len - 1) return (a[v] - a[v - stride]) / h;
    return (a[v + stride] - a[v - stride]) / (2.0f * h);
}

// 多通道的對稱 demons 力：u ＝ 2 Σ d_c g_c ／(Σ|g_c|² ＋ Σd_c²／K)，g_c ＝ ∇F_c ＋ ∇W_c
__global__ void mind_force(const float* f, const float* w, const unsigned char* inside, const float* region,
                           float* u, unsigned char* ok, int nc, int nz, int ny, int nx, float spz, float spy,
                           float spx, float k_norm) {
    size_t n = (size_t)nz * ny * nx;
    size_t v = (size_t)blockIdx.x * blockDim.x + threadIdx.x;
    if (v >= n) return;
    int i = (int)(v % nx), j = (int)((v / nx) % ny), k = (int)(v / ((size_t)nx * ny));
    size_t sy = (size_t)nx, sz = (size_t)ny * nx;
    float num0 = 0.0f, num1 = 0.0f, num2 = 0.0f, gg = 0.0f, dd = 0.0f;
    for (int c = 0; c < nc; ++c) {
        const float* fc = f + c * n;
        const float* wc = w + c * n;
        float d = fc[v] - wc[v];
        dd += d * d;
        float g0 = grad_at(fc, v, k, nz, sz, spz) + grad_at(wc, v, k, nz, sz, spz);
        float g1 = grad_at(fc, v, j, ny, sy, spy) + grad_at(wc, v, j, ny, sy, spy);
        float g2 = grad_at(fc, v, i, nx, 1, spx) + grad_at(wc, v, i, nx, 1, spx);
        num0 += d * g0; num1 += d * g1; num2 += d * g2;
        gg += g0 * g0 + g1 * g1 + g2 * g2;
    }
    float denom = gg + dd / k_norm;
    bool good = inside[v] && denom >= 1e-9f && (region == nullptr || region[v] > 0.0f);
    float scale = good ? 2.0f / fmaxf(denom, 1e-9f) : 0.0f;
    u[v] = num0 * scale; u[n + v] = num1 * scale; u[2 * n + v] = num2 * scale;
    ok[v] = good;
}
}
"""
_MODULE: Any = None


def _gpu_force(b: Backend, f_mind: Any, m_mind: Any, s: Any, spl: np.ndarray, k_norm: float,
               region: Any) -> tuple[Any, Any]:  # fmt: skip
    global _MODULE
    cp = b.xp
    if _MODULE is None:
        _MODULE = cp.RawModule(code=_KERNEL_SOURCE)
    nc, nz, ny, nx = (int(v) for v in f_mind.shape)
    n = nz * ny * nx
    w = cp.empty_like(m_mind)
    inside = cp.empty((nz, ny, nx), dtype=cp.uint8)
    u = cp.empty((3, nz, ny, nx), dtype=cp.float32)
    ok = cp.empty((nz, ny, nx), dtype=cp.uint8)
    sp = [np.float32(v) for v in spl]
    block = 256
    grid = ((n + block - 1) // block,)
    s = cp.ascontiguousarray(s, dtype=cp.float32)
    dims = (np.int32(nc), np.int32(nz), np.int32(ny), np.int32(nx))
    _MODULE.get_function("mind_warp")(grid, (block,), (m_mind, s, w, inside, *dims, *sp))
    # 沒有比對區域：傳空指標（指標是 8 bytes）
    reg = cp.ascontiguousarray(region, dtype=cp.float32) if region is not None else np.uint64(0)
    _MODULE.get_function("mind_force")(grid, (block,), (f_mind, w, inside, reg, u, ok, *dims, *sp, np.float32(k_norm)))
    return u, ok.astype(bool)


def _force(b: Backend, f_mind: Any, g_f: Any, m_mind: Any, s: Any, spl: np.ndarray, k_norm: float,
           region: Any) -> tuple[Any, Any]:  # fmt: skip
    """一次迭代的更新 u (3, z, y, x) 與有效的點：GPU 是兩個核心（變形所有通道、算力；`g_f` 不用），CPU 切塊給
    執行緒（`g_f` ＝ `_gradients`）。"""
    if b.gpu:
        return _gpu_force(b, f_mind, m_mind, s, spl, k_norm, region)
    shape = f_mind.shape[1:]
    axis = int(np.argmax(shape))  # 沿最長的一軸切：塊數多、每塊多算的那一格占比小
    parts = 1 if f_mind[0].size < PARALLEL_MIN_VOXELS else min(threads(), shape[axis] // MIN_SLAB)
    out = parallel_map(lambda sl: _force_block(f_mind, g_f, m_mind, s, spl, k_norm, region, axis, sl),
                       chunks(shape[axis], parts))  # fmt: skip
    return np.concatenate([p[0] for p in out], axis=axis + 1), np.concatenate([p[1] for p in out], axis=axis)


def run(b: Backend, fixed: np.ndarray, moving: np.ndarray, grid: Any, region: np.ndarray | None,
        params: dict[str, Any], progress: Any = None) -> tuple[Any, int, list[dict[str, Any]]]:  # fmt: skip
    """回 (內部場 (3, z, y, x), 總迭代數, 每層紀錄)；介面同 `demons.run`。"""
    xp = b.xp
    p = params
    sp = fld.spacing_kji(grid)
    f_full = b.asarray(fixed, dtype=np.float32)
    m_full = b.asarray(moving, dtype=np.float32)
    r_full = b.asarray(region, dtype=np.float32) if region is not None and p.get("mask_metric") else None
    shape = tuple(fixed.shape)
    shrinks = list(p["shrink"])
    it_p = p["iterations"]
    iters = [int(v) for v in it_p] if isinstance(it_p, list | tuple) else [int(it_p)] * len(shrinks)
    total = max(1, sum(iters))
    radius, dilation = int(p["radius"]), int(p["dilation"])
    done = 0
    s = None
    prev: fld.Level | None = None
    history: list[dict[str, Any]] = []
    n_iter = 0
    for li, shrink in enumerate(shrinks):
        t0 = time.time()
        lv = fld.make_level(shape, sp, int(shrink))
        spl = lv.spacing
        f_mind = descriptor(b, fld.downsample(b, f_full, lv), radius, dilation)
        m_mind = descriptor(b, fld.downsample(b, m_full, lv), radius, dilation)
        r_l = fld.downsample_mask(b, r_full, lv) if r_full is not None else None
        g_f = None if b.gpu else _gradients(f_mind, spl)
        if s is None or prev is None:
            s = xp.zeros((3, *lv.shape), dtype=xp.float32)
        else:
            s = fld.upsample_field(b, s, prev, lv)
        k_norm = float(np.mean(spl**2)) * 0.25
        field_sig = [float(p["sigma_mm"]) / float(v) for v in spl]
        upd_sig = float(p["update_sigma_voxels"])
        n = int(iters[li]) if li < len(iters) else int(iters[-1])
        rms_log: list[float] = []
        it = 0
        for it in range(n):
            if it > 0 and float(p["sigma_mm"]) > 0:
                s = _smooth(b, s, field_sig)
            u, ok = _force(b, f_mind, g_f, m_mind, s, spl, k_norm, r_l)
            cnt = int(ok.sum())
            rms = float(xp.sqrt((u * u).sum(axis=0)[ok].mean())) if cnt else 0.0
            s = (s + _smooth(b, u, upd_sig)).astype(xp.float32)
            done += 1
            if it % 10 == 0:
                rms_log.append(round(rms, 4))
            if progress is not None and it % 5 == 0:
                progress(min(0.99, done / total), f"MIND demons level {li + 1}/{len(shrinks)}")
            if cnt and rms < float(p["rms_stop"]):
                break
        if float(p["sigma_mm"]) > 0:
            s = _smooth(b, s, field_sig).astype(xp.float32)
        n_iter += it + 1
        done += n - (it + 1)
        history.append({"shrink": int(shrink), "iterations": it + 1, "rms": rms_log,
                        "seconds": round(time.time() - t0, 3)})  # fmt: skip
        prev = lv
        del f_mind, m_mind, g_f
    assert s is not None and prev is not None
    full = fld.Level((1, 1, 1), shape, sp)  # type: ignore[arg-type]
    return fld.upsample_field(b, s, prev, full), n_iter, history
