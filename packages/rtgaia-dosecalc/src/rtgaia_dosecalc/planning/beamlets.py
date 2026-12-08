"""子射束與劑量影響矩陣（dose-influence matrix）：通量最佳化（IMRT）與弧的初始通量（VMAT）用。

## 子射束

一個射束方向（機架、准直器、床、等中心）在等中心平面上切格子：y 方向 ＝ MLC 的葉片列（沒有 MLC 的機型用 5 mm），
x 方向每 `beamlet_mm`（預設 5 mm）一格。只留 target（＋ `margin_mm`）投影到等中心平面會碰到的格子。

## 劑量（`cccs/beamlets.cu`）

子射束 j 的 TERMA ＝ 單位通量的 TERMA G(r) × 矩形（焦點模糊）× 離軸強度；CCCS 卷積只算接收點清單：
最佳化的體素（結構裡的）且投影到等中心平面離這個子射束 `radius_mm` 以內的。外面的散射（以及漏射、機頭散射、
電子污染）不在矩陣裡 —— 由修正項補（`fmo` 每隔幾輪用完整的 CCCS／Monte Carlo 劑量算 D_full − A·x）。

單位：矩陣的值 ＝ 每個子射束 1 MU（每次）在**整個療程**（乘分次數）的劑量 Gy。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from ..delivery import bld_to_lps

KERNEL = Path(__file__).resolve().parent.parent / "cccs" / "beamlets.cu"
DEFAULT_BEAMLET_MM = 5.0
DEFAULT_MARGIN_MM = 5.0
DEFAULT_RADIUS_MM = 30.0
DEFAULT_ROW_MM = 5.0
FIELD_HALF_MM = 200.0
_MODULE: Any = None


def _module() -> Any:
    global _MODULE
    if _MODULE is None:
        import cupy as cp

        _MODULE = cp.RawModule(code=KERNEL.read_text(encoding="utf-8"), options=("-std=c++17",), backend="nvrtc")
    return _MODULE


@dataclass
class BeamGeometry:
    """最佳化用的一個射束方向（靜態）。弧在 VMAT 裡拆成很多個。"""

    name: str
    gantry_deg: float
    collimator_deg: float
    couch_deg: float
    isocenter_lps: tuple[float, float, float]
    sad_mm: float = 1000.0
    patient_position: str = "HFS"
    leaf_boundaries_mm: list[float] | None = None

    def rotation(self) -> np.ndarray:
        return bld_to_lps(self.gantry_deg, self.collimator_deg, self.couch_deg, self.patient_position)

    def source_lps(self) -> np.ndarray:
        r = bld_to_lps(self.gantry_deg, 0.0, self.couch_deg, self.patient_position)
        return np.asarray(self.isocenter_lps, dtype=np.float64) + r @ np.array([0.0, 0.0, self.sad_mm])

    def rows(self) -> np.ndarray:
        if self.leaf_boundaries_mm:
            return np.asarray(self.leaf_boundaries_mm, dtype=np.float64)
        return np.arange(-FIELD_HALF_MM, FIELD_HALF_MM + 1e-6, DEFAULT_ROW_MM)


@dataclass
class BeamletSet:
    beam: BeamGeometry
    rects: np.ndarray
    """(n, 4)：x0, x1, y0, y1（等中心平面 mm，BLD）。"""
    row: np.ndarray
    """(n,) 葉片列。"""
    col: np.ndarray
    """(n,) x 方向的格子編號（x0 ＝ x_edges[col]）。"""
    x_edges: np.ndarray
    amp: np.ndarray = field(default_factory=lambda: np.zeros(0))

    @property
    def n(self) -> int:
        return int(len(self.rects))


def project(beam: BeamGeometry, points_lps: np.ndarray) -> np.ndarray:
    """(N, 3) LPS → (N, 3)：等中心平面的 (x, y) 投影 ＋ 沿射束軸距等中心平面的距離 z（BLD，往射源為正）。"""
    r = beam.rotation()
    b = (np.asarray(points_lps, dtype=np.float64) - np.asarray(beam.isocenter_lps)) @ r  # 每列 ＝ Rᵀ (p − iso)
    mag = beam.sad_mm / np.maximum(beam.sad_mm - b[:, 2], 1.0)
    return np.stack([b[:, 0] * mag, b[:, 1] * mag, b[:, 2]], axis=1)


def make_beamlets(
    beam: BeamGeometry, target_points_lps: np.ndarray, *, beamlet_mm: float = DEFAULT_BEAMLET_MM,
    margin_mm: float = DEFAULT_MARGIN_MM,
) -> BeamletSet:  # fmt: skip
    """target 的體素中心投影 → 碰到的格子（再往外擴 `margin_mm`）。"""
    rows = beam.rows()
    p = project(beam, target_points_lps)
    x_edges = np.arange(-FIELD_HALF_MM, FIELD_HALF_MM + 1e-6, beamlet_mm)
    nx, ny = len(x_edges) - 1, len(rows) - 1
    hit = np.zeros((ny, nx), dtype=bool)
    if len(p):
        # 擴 margin：每個點的 (x ± m, y ± m) 方形碰到的格子都算
        for dxm in np.linspace(-margin_mm, margin_mm, 5):
            for dym in np.linspace(-margin_mm, margin_mm, 5):
                ci = np.searchsorted(x_edges, p[:, 0] + dxm, side="right") - 1
                ri = np.searchsorted(rows, p[:, 1] + dym, side="right") - 1
                ok = (ci >= 0) & (ci < nx) & (ri >= 0) & (ri < ny)
                hit[ri[ok], ci[ok]] = True
    rr, cc = np.nonzero(hit)
    rects = np.stack([x_edges[cc], x_edges[cc + 1], rows[rr], rows[rr + 1]], axis=1) if len(rr) else np.zeros((0, 4))
    return BeamletSet(beam=beam, rects=rects, row=rr.astype(np.int32), col=cc.astype(np.int32), x_edges=x_edges)


@dataclass
class DoseMatrix:
    """A：(N_voi, N_beamlet) 的稀疏矩陣（`spmv.DetCSR`：只存 Aᵀ 的 CSR、確定性的乘法，float32），每個子射束 1 MU（每次）
    → 整個療程的劑量 Gy。"""

    A: Any
    sets: list[BeamletSet]
    voi: np.ndarray
    """最佳化的體素在計算網格裡的平坦索引。"""
    seconds: float = 0.0

    @property
    def n_beamlets(self) -> int:
        return int(self.A.shape[1])

    def beam_slices(self) -> list[slice]:
        out, a = [], 0
        for s in self.sets:
            out.append(slice(a, a + s.n))
            a += s.n
        return out


def dose_matrix(
    prep: Any, g: Any, sets: list[BeamletSet], voi: np.ndarray, *, fractions: int, radius_mm: float = DEFAULT_RADIUS_MM,
    progress: Any = None,
) -> DoseMatrix:  # fmt: skip
    """`prep` ＝ `cccs.engine.Prepared`（核、能譜、MU 校正）；`g` ＝ `cccs.gpu.Grid3`（病人在 GPU 上）。"""
    import time

    import cupy as cp

    from ..cccs import fluence as fl
    from ..cccs import gpu
    from . import spmv

    t0 = time.time()
    # 已經在 GPU 上的大矩陣（例如通量最佳化的，建開口最佳化的細扇區矩陣時）先搬到主記憶體，用到時自動搬回來
    spmv.make_room()
    model = prep.model
    p = model["params"]
    ef_frac = float((p.get("extra_focal") or {}).get("fraction") or 0.0)
    ec_frac = float((p.get("electron_contamination") or {}).get("fraction") or 0.0)
    gy_per_raw = float(model["calibration"]["gy_per_mu"]) / prep.raw_per_mu * fractions
    nz, ny, nx = g.shape
    ii = voi % nx
    jj = (voi // nx) % ny
    kk = voi // (nx * ny)
    centers = np.stack(
        [g.corner[0] + (ii + 0.5) * g.spacing[0], g.corner[1] + (jj + 0.5) * g.spacing[1],
         g.corner[2] + (kk + 0.5) * g.spacing[2]], axis=1,
    )  # fmt: skip
    mlc = next((s for name, s in p["collimators"].items() if name.startswith("MLC")), None)
    z_mlc = (float(mlc["source_to_upstream_mm"]) + float(mlc["thickness_mm"]) / 2) if mlc else 500.0
    # 每個射束算完就把非零的元素搬到主記憶體、最後一次放回 GPU：GPU 上只有最後那份（每個元素 8 bytes）＋一個射束的暫存，
    # 不是全部的片段加上接起來的那份（大的 VMAT 矩陣好幾億個元素，兩份就放不進 12 GB 的顯示卡）
    rows_h: list[np.ndarray] = []
    vals_h: list[np.ndarray] = []
    counts_i: list = []
    col0 = 0
    voi_gpu = cp.asarray(voi.astype(np.int32))
    for bi, s in enumerate(sets):
        beam = s.beam
        sad = beam.sad_mm
        sig = max(0.3, float(p.get("focal_spot_sigma_mm") or 0.0) * (sad - z_mlc) / z_mlc)
        centre = 0.5 * (s.rects[:, 0:2].sum(axis=1)), 0.5 * (s.rects[:, 2:4].sum(axis=1))
        s.amp = (1.0 - ef_frac - ec_frac) * fl.offaxis(model, np.hypot(*centre), sad) / prep.ref_mean * gy_per_raw
        if s.n == 0:
            continue
        # 單位通量的 TERMA（只要蓋住全部子射束 ＋ 模糊）
        lo_x, hi_x = s.rects[:, 0].min() - 10, s.rects[:, 1].max() + 10
        lo_y, hi_y = s.rects[:, 2].min() - 10, s.rects[:, 3].max() + 10
        xs = np.arange(lo_x, hi_x + 1e-6, 1.0)
        ys = np.arange(lo_y, hi_y + 1e-6, 1.0)
        ones = fl.FluenceMap(
            values=np.ones((len(ys), len(xs)), dtype=np.float32), x0=float(xs[0]), y0=float(ys[0]), d=1.0
        )
        G = g.zeros()
        rot = beam.rotation()
        gpu.terma(g, G, prep.spectrum, rot=rot, source=beam.source_lps(), iso=beam.isocenter_lps, sad=sad, fluence=ones)
        # 接收點：投影離子射束 radius 以內的最佳化體素
        pr = cp.asarray(project(beam, centers)[:, :2].astype(np.float32))
        rects = cp.asarray(s.rects.astype(np.float32))
        recv_parts, owner_parts = [], []
        for j in range(s.n):
            x0, x1, y0, y1 = rects[j]
            sel = cp.nonzero((pr[:, 0] > x0 - radius_mm) & (pr[:, 0] < x1 + radius_mm) & (pr[:, 1] > y0 - radius_mm)
                             & (pr[:, 1] < y1 + radius_mm))[0]  # fmt: skip
            recv_parts.append(sel.astype(cp.int32))
            owner_parts.append(cp.full(sel.size, j, dtype=cp.int32))
        rows_local = cp.concatenate(recv_parts) if recv_parts else cp.zeros(0, cp.int32)
        owner = cp.concatenate(owner_parts) if owner_parts else cp.zeros(0, cp.int32)
        recv_flat = voi_gpu[rows_local]
        out = cp.zeros(int(rows_local.size), dtype=cp.float32)
        axis = np.asarray(beam.isocenter_lps) - beam.source_lps()
        dirs, cones, w = gpu.directions(axis, prep.zenith_edges)
        rect5 = np.concatenate([s.rects, s.amp[:, None]], axis=1).astype(np.float32)
        f32 = np.float32
        n = int(rows_local.size)
        if n:
            _module().get_function("beamlet_dose")(
                (gpu._blocks(n),), (gpu.THREADS,),
                (out, recv_flat, np.uint64(0), owner, np.int32(n), cp.asarray(rect5), G, g.rho,
                 np.int32(nx), np.int32(ny), np.int32(nz), *(f32(v) for v in g.spacing), *(f32(v) for v in g.corner),
                 cp.asarray(rot.astype(np.float32).ravel()), *(f32(v) for v in beam.isocenter_lps), f32(sad),
                 f32(1.0 / (math.sqrt(2.0) * sig)), np.int32(len(dirs)), cp.asarray(dirs.astype(np.float32).ravel()),
                 cp.asarray(cones), cp.asarray(w.astype(np.float32)),
                 cp.asarray(np.ascontiguousarray(prep.ck, np.float32)),
                 np.int32(prep.ck.shape[1]), f32(prep.radii_r0), f32(prep.radii_h), f32(0.5 * min(g.spacing)),
                 f32(gpu.STEP_GROWTH), f32(gpu.STEP_MAX_MM), f32(gpu.T_MAX_MM), f32(1e9)),
            )  # fmt: skip
        keep = out > 0
        counts_i.append(cp.bincount(owner[keep], minlength=s.n))
        rows_h.append(cp.asnumpy(rows_local[keep]))
        vals_h.append(cp.asnumpy(out[keep]))
        del rows_local, owner, recv_flat, out, keep, G, pr
        col0 += s.n
        if progress is not None:
            progress((bi + 1) / len(sets))
    # 資料是一個子射束（行）接一個算的、每行的接收點由小到大 → 直接就是 Aᵀ 的 CSR，不必 COO 排序也不必轉置
    counts = cp.concatenate(counts_i) if counts_i else cp.zeros(0, cp.int64)
    indptr = cp.concatenate([cp.zeros(1, cp.int64), cp.cumsum(counts, dtype=cp.int64)])
    nnz = int(indptr[-1])
    r = cp.empty(nnz, dtype=cp.int32)
    v = cp.empty(nnz, dtype=cp.float32)
    o = 0
    for rh, vh in zip(rows_h, vals_h, strict=True):
        r[o : o + rh.size].set(rh.astype(np.int32, copy=False))
        v[o : o + vh.size].set(vh.astype(np.float32, copy=False))
        o += rh.size
    del rows_h, vals_h
    A = spmv.DetCSR.from_arrays(indptr, r, v, (col0, len(voi))).T
    return DoseMatrix(A=A, sets=sets, voi=voi, seconds=time.time() - t0)
