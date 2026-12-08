"""呼叫 `cccs.cu`：TERMA 與 collapsed cone 卷積（CuPy、NVRTC 編譯，跟 `gpumc` 一樣不需要系統的 nvcc）。

網格陣列都是 (nz, ny, nx)；`corner` 是第一個體素的外緣角（中心 − 半個體素），mm，LPS。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

KERNEL = Path(__file__).with_name("cccs.cu")
THREADS = 128
AZIMUTHS = 8
"""每個圓錐分成幾個方位角方向（collapsed lines）：10 個天頂圓錐 × 8 ＝ 80 個方向。"""
STEP_GROWTH = 0.08
"""卷積沿方向的步伐：Δs ＝ clip(0.08·s, s0, smax)（核在遠處平滑，步伐跟著變大）。"""
STEP_MAX_MM = 12.0
T_MAX_MM = 600.0
NEAR_VOXELS = 1.0
"""接收點一個體素以內的步取體素本身的 TERMA（不內插）：TERMA 已經是體素平均，再三線性內插會把射野邊緣多抹開約一個
體素 —— 4 mm 網格上 10 × 10 的半影（80–20%）比 Monte Carlo 寬 1.1 mm、1 cm 射野的輸出低 2.7%；改了之後 0.3 mm、
＋0.6%。"""
RHO_AIR = 0.02

_MODULE: Any = None


def _module() -> Any:
    global _MODULE
    if _MODULE is None:
        import cupy as cp

        _MODULE = cp.RawModule(code=KERNEL.read_text(encoding="utf-8"), options=("-std=c++17",), backend="nvrtc")
    return _MODULE


def _blocks(n: int) -> int:
    import cupy as cp

    sm = cp.cuda.Device().attributes["MultiProcessorCount"]
    return int(max(1, min(sm * 32, math.ceil(n / THREADS))))


@dataclass
class Grid3:
    """GPU 上的病人：密度、材質、網格幾何（每個引擎呼叫建一次，射束之間共用）。"""

    rho: Any
    mat: Any
    shape: tuple[int, int, int]
    spacing: tuple[float, float, float]
    corner: tuple[float, float, float]

    @classmethod
    def upload(cls, rho: np.ndarray, mat: np.ndarray, spacing: tuple[float, ...], corner: tuple[float, ...]) -> Grid3:
        import cupy as cp

        return cls(
            rho=cp.asarray(np.ascontiguousarray(rho, dtype=np.float32)),
            mat=cp.asarray(np.ascontiguousarray(mat, dtype=np.uint8)),
            shape=tuple(int(v) for v in rho.shape),  # type: ignore[arg-type]
            spacing=tuple(float(v) for v in spacing),  # type: ignore[arg-type]
            corner=tuple(float(v) for v in corner),  # type: ignore[arg-type]
        )

    def zeros(self) -> Any:
        import cupy as cp

        return cp.zeros(self.shape, dtype=cp.float32)


@dataclass
class Spectrum:
    """TERMA 用的能譜線：能量、光子數比例（總和 1）、每個材質每條線的 μ/ρ（1/mm 在 ρ ＝ 1 g/cm³）。"""

    energies: Any
    fractions: Any
    mu_rho: Any
    ne: int

    @classmethod
    def build(cls, tb: Any, energies: np.ndarray, weights: np.ndarray, max_lines: int = 24) -> Spectrum:
        import cupy as cp

        e = np.asarray(energies, dtype=np.float64)
        w = np.asarray(weights, dtype=np.float64)
        if len(e) > max_lines:  # 合併相鄰的線（能量用權重平均）
            groups = np.array_split(np.arange(len(e)), max_lines)
            e = np.array([np.average(e[g], weights=np.maximum(w[g], 1e-30)) for g in groups])
            w = np.array([w[g].sum() for g in groups])
        w = w / w.sum()
        total = tb.values[[0, 1, 2]].sum(axis=0) / tb.rho_ref[:, None].astype(np.float64)  # (nmat, ne_tab)
        mu = np.stack([np.interp(np.log(e), np.log(tb.energies), total[m]) for m in range(total.shape[0])])
        return cls(
            energies=cp.asarray(e.astype(np.float32)),
            fractions=cp.asarray(w.astype(np.float32)),
            mu_rho=cp.asarray(np.ascontiguousarray(mu, dtype=np.float32)),
            ne=len(e),
        )


def terma(
    g: Grid3, out: Any, spec: Spectrum, *, rot: np.ndarray, source: np.ndarray, iso: tuple[float, ...], sad: float,
    fluence: Any, raddepth: Any = None,
) -> None:  # fmt: skip
    """`out += TERMA`（相對值）。`fluence` 是 `fluence.FluenceMap`；`rot` 是 BLD → LPS。"""
    import cupy as cp

    nz, ny, nx = g.shape
    f32 = np.float32
    flu = cp.asarray(np.ascontiguousarray(fluence.values, dtype=np.float32))
    step = f32(0.5 * min(g.spacing))
    _module().get_function("terma")(
        (_blocks(nx * ny * nz),), (THREADS,),
        (out, raddepth if raddepth is not None else np.uint64(0), g.mat, g.rho,
         np.int32(nx), np.int32(ny), np.int32(nz), *(f32(v) for v in g.spacing), *(f32(v) for v in g.corner),
         cp.asarray(np.asarray(rot, dtype=np.float32).ravel()),
         *(f32(v) for v in source), *(f32(v) for v in iso), f32(sad), flu, np.int32(flu.shape[1]),
         np.int32(flu.shape[0]), f32(fluence.x0), f32(fluence.y0), f32(fluence.d), np.int32(spec.ne), spec.energies,
         spec.fractions, spec.mu_rho, step, f32(RHO_AIR)),
    )  # fmt: skip


def directions(
    axis: np.ndarray, zenith_edges_deg: np.ndarray, azimuths: int = AZIMUTHS
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """每個圓錐 `azimuths` 條線：(方向 (n, 3) LPS, 圓錐編號 (n,), 權重 (n,))。`axis` ＝ 光子前進的方向。"""
    w = np.asarray(axis, dtype=np.float64)
    w = w / np.linalg.norm(w)
    helper = np.array([1.0, 0.0, 0.0]) if abs(w[0]) < 0.9 else np.array([0.0, 1.0, 0.0])
    u = np.cross(w, helper)
    u /= np.linalg.norm(u)
    v = np.cross(w, u)
    edges = np.radians(np.asarray(zenith_edges_deg, dtype=np.float64))
    dirs, cones, weights = [], [], []
    for i in range(len(edges) - 1):
        th = 0.5 * (edges[i] + edges[i + 1])
        for j in range(azimuths):
            ph = (j + 0.5) * 2 * math.pi / azimuths + (0.5 * math.pi / azimuths if i % 2 else 0.0)
            d = math.sin(th) * (math.cos(ph) * u + math.sin(ph) * v) + math.cos(th) * w
            dirs.append(d)
            cones.append(i)
            weights.append(1.0 / azimuths)
    return np.asarray(dirs), np.asarray(cones, dtype=np.int32), np.asarray(weights)


def dose(
    g: Grid3, out: Any, terma_grid: Any, ck: np.ndarray, radii_r0: float, radii_h: float, dirs: np.ndarray,
    cones: np.ndarray, weights: np.ndarray, *, receivers: Any = None, step0_mm: float | None = None,
) -> None:  # fmt: skip
    """`out += Σ_方向 Σ_步 T × ΔCK`（相對值）。`receivers` 給了就只算那些體素（`out` 的長度 ＝ 接收點數）。"""
    import cupy as cp

    nz, ny, nx = g.shape
    f32 = np.float32
    n = int(receivers.size) if receivers is not None else nx * ny * nz
    s0 = step0_mm if step0_mm is not None else 0.5 * min(g.spacing)
    _module().get_function("dose")(
        (_blocks(n),), (THREADS,),
        (out, terma_grid, g.rho, np.int32(nx), np.int32(ny), np.int32(nz), *(f32(v) for v in g.spacing),
         np.int32(len(dirs)), cp.asarray(np.asarray(dirs, dtype=np.float32).ravel()),
         cp.asarray(np.asarray(cones, dtype=np.int32)), cp.asarray(np.asarray(weights, dtype=np.float32)),
         cp.asarray(np.ascontiguousarray(ck, dtype=np.float32)), np.int32(ck.shape[1]), f32(radii_r0), f32(radii_h),
         f32(s0), f32(STEP_GROWTH), f32(STEP_MAX_MM), f32(T_MAX_MM), f32(RHO_AIR),
         receivers if receivers is not None else np.uint64(0), np.int32(n if receivers is not None else 0),
         f32(NEAR_VOXELS * min(g.spacing))),
    )  # fmt: skip
