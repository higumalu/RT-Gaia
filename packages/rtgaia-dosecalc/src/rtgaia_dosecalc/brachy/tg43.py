"""TG-43（AAPM TG-43U1，Rivard et al. 2004）：水中的劑量率，線射源 2D 與 1D 近似。

    Ḋ(r, θ) ＝ S_K · Λ · G_L(r, θ)／G_L(r₀, θ₀) · g_L(r) · F(r, θ)                     （2D）
    Ḋ(r)    ＝ S_K · Λ · G_L(r, θ₀)／G_L(r₀, θ₀) · g_L(r) · φ_an(r)                      （1D，方向不明的種子）

r₀ ＝ 1 cm、θ₀ ＝ 90°；G_L ＝ β／(L·r·sinθ)（β 是活性段對這一點的張角），L ＝ 0 時退化成 1／r²。θ 從射源軸的
「尖端」方向量起（0°），180° 是導線那一側。

## 內插與外插（TG-43U1 的建議）

* g_L(r)：r 線性內插；r < r_min 用 g_L(r_min)；r > r_max 照最後兩點對數線性外插。
* F(r, θ)：雙線性；表外（r 或 θ）取最近的值；表只有 0–90° 時 θ > 90° 照 180° − θ 對稱。
* φ_an(r)：資料有就用（線性、表外取端點），沒有就從 F 以立體角加權積分。

## 離射源太近

離活性段 < `Y_MIN_CM`（0.5 mm）的點推到 0.5 mm 算（射源裡面與表面的劑量沒有物理意義；TPS 一樣會截）；
軸上、活性段端點外面的點照算（G_L 取極限）。

## 速度

先把表展開成細的等距表（g_L 每 0.05 mm、F 每 0.2 mm × 0.25°），GPU（CuPy）一個執行緒一個體素、逐一加總停留點；
沒有 CuPy／GPU 時用 numpy（同一份細表，結果一樣到 1e-6）。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

import numpy as np

from .sources import TG43Source

R0_CM = 1.0
THETA0_DEG = 90.0
Y_MIN_CM = 0.05
R_TAB_MAX_CM = 40.0
DR_G_CM = 0.005
DR_F_CM = 0.02
DTH_F_DEG = 0.25
MODES = ("2d", "1d")


def geometry(r_cm: Any, theta_deg: Any, length_cm: float) -> np.ndarray:
    """G_L(r, θ)（cm⁻²）；L ＝ 0 → 1／r²。軸上（sinθ → 0）用張角式的極限（數值上穩定）。"""
    r = np.asarray(r_cm, dtype=np.float64)
    th = np.radians(np.asarray(theta_deg, dtype=np.float64))
    y = np.maximum(np.abs(r * np.sin(th)), 1e-9)
    z = r * np.cos(th)
    if length_cm <= 0:
        return 1.0 / np.maximum(r * r, 1e-18)
    h = length_cm / 2
    beta = np.arctan2(y, z - h) - np.arctan2(y, z + h)
    return beta / (length_cm * y)


def g_l(src: TG43Source, r_cm: Any) -> np.ndarray:
    r = np.asarray(r_cm, dtype=np.float64)
    out = np.interp(r, src.r_g, src.g_l)
    if len(src.r_g) >= 2 and src.g_l[-1] > 0 and src.g_l[-2] > 0:
        r1, r2 = src.r_g[-2], src.r_g[-1]
        slope = (math.log(src.g_l[-1]) - math.log(src.g_l[-2])) / (r2 - r1)
        far = r > r2
        out = np.where(far, src.g_l[-1] * np.exp(slope * (np.minimum(r, R_TAB_MAX_CM) - r2)), out)
    return out


def anisotropy(src: TG43Source, r_cm: Any, theta_deg: Any) -> np.ndarray:
    """F(r, θ)：雙線性；表外取最近；只有 0–90° 的表照對稱。"""
    r = np.clip(np.asarray(r_cm, dtype=np.float64), src.r_f[0], src.r_f[-1])
    th = np.asarray(theta_deg, dtype=np.float64)
    if src.theta_f[-1] <= 90.0 + 1e-6:
        th = np.where(th > 90.0, 180.0 - th, th)
    th = np.clip(th, src.theta_f[0], src.theta_f[-1])
    ir = np.clip(np.searchsorted(src.r_f, r, side="right") - 1, 0, len(src.r_f) - 2)
    it = np.clip(np.searchsorted(src.theta_f, th, side="right") - 1, 0, len(src.theta_f) - 2)
    r0, r1 = src.r_f[ir], src.r_f[ir + 1]
    t0, t1 = src.theta_f[it], src.theta_f[it + 1]
    fr = np.where(r1 > r0, (r - r0) / np.where(r1 > r0, r1 - r0, 1.0), 0.0)
    ft = np.where(t1 > t0, (th - t0) / np.where(t1 > t0, t1 - t0, 1.0), 0.0)
    f = src.f
    return ((1 - ft) * ((1 - fr) * f[it, ir] + fr * f[it, ir + 1])
            + ft * ((1 - fr) * f[it + 1, ir] + fr * f[it + 1, ir + 1]))  # fmt: skip


def phi_an(src: TG43Source, r_cm: Any) -> np.ndarray:
    """1D 的各向異性因子：資料有就內插，沒有就從 F 積分（立體角加權的平均劑量 ÷ 橫軸的劑量）。"""
    r = np.asarray(r_cm, dtype=np.float64)
    if src.r_phi is not None and src.phi_an is not None:
        return np.interp(r, src.r_phi, src.phi_an)
    return phi_an_from_f(src, r)


def phi_an_from_f(src: TG43Source, r_cm: Any, n: int = 721) -> np.ndarray:
    r = np.atleast_1d(np.asarray(r_cm, dtype=np.float64))
    th = np.linspace(0.0, 180.0, n)
    rr, tt = np.meshgrid(r, th, indexing="ij")
    w = anisotropy(src, rr, tt) * geometry(rr, tt, src.active_length_cm) / geometry(rr, 90.0, src.active_length_cm)
    vals = 0.5 * np.trapezoid(w * np.sin(np.radians(tt)), np.radians(th), axis=1)
    return vals.reshape(np.shape(r_cm)) if np.ndim(r_cm) else vals[0]


def clip_near_source(y: Any, z: Any, length_cm: float) -> tuple[np.ndarray, np.ndarray]:
    """離活性段 < `Y_MIN_CM` 的點推到 `Y_MIN_CM`（活性段旁邊往外推、端點外面沿軸距不變只加大離軸距離）；
    軸上、端點外面的點不動（G_L 用極限）。"""
    y = np.asarray(y, dtype=np.float64)
    z = np.asarray(z, dtype=np.float64)
    h = length_cm / 2
    dz = np.maximum(np.abs(z) - h, 0.0)
    need = np.sqrt(np.maximum(Y_MIN_CM**2 - dz * dz, 0.0))
    return np.maximum(np.maximum(y, need), 1e-6), z


def dose_rate(src: TG43Source, r_cm: Any, theta_deg: Any = 90.0, mode: str = "2d") -> np.ndarray:
    """每單位空氣比釋動能強度的劑量率（cGy h⁻¹ U⁻¹），直接從原始表算（驗證用；體積計算用 `dose_on_grid`）。"""
    r = np.asarray(r_cm, dtype=np.float64)
    th = np.asarray(theta_deg, dtype=np.float64)
    y, z = clip_near_source(r * np.abs(np.sin(np.radians(th))), r * np.cos(np.radians(th)), src.active_length_cm)
    r_eff = np.hypot(y, z)
    th_eff = np.degrees(np.arctan2(y, z))
    g0 = geometry(R0_CM, THETA0_DEG, src.active_length_cm)
    if mode == "1d":
        return src.dose_rate_constant * geometry(r_eff, 90.0, src.active_length_cm) / g0 * g_l(src, r_eff) * phi_an(
            src, r_eff
        )
    return (src.dose_rate_constant * geometry(r_eff, th_eff, src.active_length_cm) / g0 * g_l(src, r_eff)
            * anisotropy(src, r_eff, th_eff))  # fmt: skip


@dataclass
class FineTables:
    g: np.ndarray
    """g_L 在 r ＝ i·DR_G_CM（i ＝ 0…）。"""
    phi: np.ndarray
    """φ_an，同一個 r 格子。"""
    f: np.ndarray
    """(nθ, nr)：F 在 θ ＝ j·DTH_F_DEG、r ＝ i·DR_F_CM（表外照最近值展開）。"""
    length_cm: float
    lam: float
    g0: float


def fine_tables(src: TG43Source) -> FineTables:
    r = np.arange(0.0, R_TAB_MAX_CM + DR_G_CM / 2, DR_G_CM)
    g = g_l(src, np.maximum(r, 1e-6))
    phi = phi_an(src, np.maximum(r, Y_MIN_CM))
    rf = np.arange(0.0, min(R_TAB_MAX_CM, float(src.r_f[-1])) + DR_F_CM, DR_F_CM)
    th = np.arange(0.0, 180.0 + DTH_F_DEG / 2, DTH_F_DEG)
    rr, tt = np.meshgrid(rf, th, indexing="xy")
    f = anisotropy(src, rr, tt)
    return FineTables(g=g.astype(np.float32), phi=phi.astype(np.float32), f=f.astype(np.float32),
                      length_cm=float(src.active_length_cm), lam=float(src.dose_rate_constant),
                      g0=float(geometry(R0_CM, THETA0_DEG, src.active_length_cm)))  # fmt: skip


@dataclass
class Dwells:
    """停留點（病人 LPS mm）、軸（單位向量，指向尖端；全 0 ＝ 方向不明 → 1D）、權重（U·h：S_K × 有效時間）。"""

    positions_mm: np.ndarray
    axes: np.ndarray
    weights_uh: np.ndarray

    def __len__(self) -> int:
        return len(self.weights_uh)


_KERNEL = r"""
extern "C" __global__ void tg43(float *out, int nx, int ny, int nz, const double *aff, const float *dw, int nd,
                                const float *gtab, int ng, float dr_g, const float *ptab,
                                const float *ftab, int nfr, float dr_f, int nft, float dth_f,
                                float L, float lam, float g0, float ymin, int mode) {
  long long n = (long long)nx * ny * nz;
  for (long long v = blockIdx.x * (long long)blockDim.x + threadIdx.x; v < n; v += (long long)gridDim.x * blockDim.x) {
    int i = (int)(v % nx), j = (int)((v / nx) % ny), k = (int)(v / ((long long)nx * ny));
    double px = aff[0] * i + aff[1] * j + aff[2] * k + aff[3];
    double py = aff[4] * i + aff[5] * j + aff[6] * k + aff[7];
    double pz = aff[8] * i + aff[9] * j + aff[10] * k + aff[11];
    double acc = 0.0;
    for (int d = 0; d < nd; ++d) {
      const float *q = dw + 7 * d;
      float dx = (float)(px - q[0]) * 0.1f, dy = (float)(py - q[1]) * 0.1f, dz = (float)(pz - q[2]) * 0.1f;  // cm
      float ax = q[3], ay = q[4], az = q[5];
      float r2 = dx * dx + dy * dy + dz * dz;
      float z, y;
      bool oned = mode == 1 || (ax == 0.0f && ay == 0.0f && az == 0.0f);
      if (oned) {
        z = 0.0f;
        y = sqrtf(r2);
      } else {
        z = dx * ax + dy * ay + dz * az;
        y = sqrtf(fmaxf(r2 - z * z, 0.0f));
      }
      float ez = fmaxf(fabsf(z) - 0.5f * L, 0.0f);
      // push points closer than ymin to the active segment outwards
      y = fmaxf(fmaxf(y, sqrtf(fmaxf(ymin * ymin - ez * ez, 0.0f))), 1e-6f);
      float r = sqrtf(y * y + z * z);
      float G;
      if (L > 0.0f) {
        float h = 0.5f * L;
        G = (atan2f(y, z - h) - atan2f(y, z + h)) / (L * y);
      } else {
        G = 1.0f / (r * r);
      }
      float xg = r / dr_g;
      int ig = min((int)xg, ng - 2);
      float tg = fminf(xg - ig, 1.0f);
      float g = gtab[ig] + tg * (gtab[ig + 1] - gtab[ig]);
      float a;
      if (oned) {
        a = ptab[ig] + tg * (ptab[ig + 1] - ptab[ig]);
      } else {
        float th = atan2f(y, z) * 57.29577951f;
        float xr = fminf(r / dr_f, (float)(nfr - 1)), xt = th / dth_f;
        int ir = min((int)xr, nfr - 2), it = min((int)xt, nft - 2);
        float fr = fminf(xr - ir, 1.0f), ft = fminf(xt - it, 1.0f);
        const float *f0 = ftab + (long long)it * nfr, *f1 = f0 + nfr;
        a = (1.0f - ft) * ((1.0f - fr) * f0[ir] + fr * f0[ir + 1]) + ft * ((1.0f - fr) * f1[ir] + fr * f1[ir + 1]);
      }
      acc += (double)q[6] * (double)(G * g * a);
    }
    out[v] = (float)(acc * lam / g0 * 0.01);  // cGy → Gy
  }
}
"""


def _gpu() -> Any:
    try:
        import cupy as cp

        if cp.cuda.runtime.getDeviceCount() < 1:
            return None
        return cp
    except Exception:  # noqa: BLE001 - 沒有 CuPy、驅動不合：用 CPU
        return None


def _affine(grid: Any) -> np.ndarray:
    m = grid.index_to_world_matrix
    return np.ascontiguousarray(m[:3, :4].reshape(12), dtype=np.float64)


def dose_on_grid(src: TG43Source, grid: Any, dwells: Dwells, *, mode: str = "2d",
                 use_gpu: bool | None = None) -> tuple[np.ndarray, str]:  # fmt: skip
    """每個體素中心的劑量（Gy，`(k, j, i)`）＝ Σ 停留點 Ḋ／S_K × 權重（U·h）。回 (劑量, 用的裝置 `gpu`／`cpu`)。"""
    if mode not in MODES:
        raise ValueError(f"mode 要是 {'/'.join(MODES)}")
    tab = fine_tables(src)
    nx, ny, nz = (int(v) for v in grid.size)
    dw = np.zeros((max(1, len(dwells)), 7), dtype=np.float32)
    if len(dwells):
        dw[:, 0:3] = dwells.positions_mm
        dw[:, 3:6] = dwells.axes
        dw[:, 6] = dwells.weights_uh
    cp = _gpu() if use_gpu in (None, True) else None
    if use_gpu and cp is None:
        raise RuntimeError("要 GPU 但 CuPy／GPU 不能用")
    if cp is not None:
        kernel = cp.RawKernel(_KERNEL, "tg43")
        out = cp.zeros(nx * ny * nz, dtype=cp.float32)
        threads = 256
        blocks = int(min(65535, math.ceil(nx * ny * nz / threads)))
        kernel(
            (blocks,), (threads,),
            (out, np.int32(nx), np.int32(ny), np.int32(nz), cp.asarray(_affine(grid)), cp.asarray(dw),
             np.int32(len(dwells)), cp.asarray(tab.g), np.int32(len(tab.g)), np.float32(DR_G_CM), cp.asarray(tab.phi),
             cp.asarray(np.ascontiguousarray(tab.f)), np.int32(tab.f.shape[1]), np.float32(DR_F_CM),
             np.int32(tab.f.shape[0]), np.float32(DTH_F_DEG), np.float32(tab.length_cm), np.float32(tab.lam),
             np.float32(tab.g0), np.float32(Y_MIN_CM), np.int32(1 if mode == "1d" else 0)),
        )  # fmt: skip
        return cp.asnumpy(out).reshape(nz, ny, nx), "gpu"
    return _dose_cpu(tab, grid, dw[: len(dwells)], mode), "cpu"


def _dose_cpu(tab: FineTables, grid: Any, dw: np.ndarray, mode: str, chunk: int = 1 << 20) -> np.ndarray:
    """跟 kernel 同一套算法（numpy）：體素分塊、逐一加總停留點。"""
    nx, ny, nz = (int(v) for v in grid.size)
    n = nx * ny * nz
    aff = _affine(grid).reshape(3, 4)
    out = np.zeros(n, dtype=np.float64)
    ng, nfr, nft = len(tab.g), tab.f.shape[1], tab.f.shape[0]
    g = tab.g.astype(np.float64)
    ph = tab.phi.astype(np.float64)
    f = tab.f.astype(np.float64)
    for s in range(0, n, chunk):
        v = np.arange(s, min(n, s + chunk))
        i, j, k = v % nx, (v // nx) % ny, v // (nx * ny)
        p = aff[:, :3] @ np.vstack([i, j, k]).astype(np.float64) + aff[:, 3:4]
        acc = np.zeros(len(v))
        for q in dw:
            d = (p - q[0:3, None].astype(np.float64)) * 0.1
            ax = q[3:6].astype(np.float64)
            r2 = (d * d).sum(axis=0)
            oned = mode == "1d" or not np.any(ax)
            if oned:
                z = np.zeros_like(r2)
                y = np.sqrt(r2)
            else:
                z = ax @ d
                y = np.sqrt(np.maximum(r2 - z * z, 0.0))
            y, _ = clip_near_source(y, z, tab.length_cm)
            r = np.hypot(y, z)
            if tab.length_cm > 0:
                h = tab.length_cm / 2
                gg = (np.arctan2(y, z - h) - np.arctan2(y, z + h)) / (tab.length_cm * y)
            else:
                gg = 1.0 / (r * r)
            xg = r / DR_G_CM
            ig = np.minimum(xg.astype(np.int64), ng - 2)
            tg = np.minimum(xg - ig, 1.0)
            gv = g[ig] + tg * (g[ig + 1] - g[ig])
            if oned:
                a = ph[ig] + tg * (ph[ig + 1] - ph[ig])
            else:
                th = np.degrees(np.arctan2(y, z))
                xr = np.minimum(r / DR_F_CM, nfr - 1)
                xt = th / DTH_F_DEG
                ir = np.minimum(xr.astype(np.int64), nfr - 2)
                it = np.minimum(xt.astype(np.int64), nft - 2)
                fr = np.minimum(xr - ir, 1.0)
                ft = np.minimum(xt - it, 1.0)
                a = ((1 - ft) * ((1 - fr) * f[it, ir] + fr * f[it, ir + 1])
                     + ft * ((1 - fr) * f[it + 1, ir] + fr * f[it + 1, ir + 1]))  # fmt: skip
            acc += float(q[6]) * gg * gv * a
        out[s : s + len(v)] = acc * tab.lam / tab.g0 * 0.01
    return out.reshape(nz, ny, nx).astype(np.float32)
