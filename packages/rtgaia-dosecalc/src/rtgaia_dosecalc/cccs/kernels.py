"""CCCS 的能量沉積點核：**用我們自己的 GPU Monte Carlo 在水裡產生**（不用外部的核資料；物理跟 `gpumc` 一致）。

## 產生（`monoenergetic`）

光子從原點沿 +z 出發、在原點一定作用一次（`transport.Source(kind="kernel")`），之後所有粒子照常追蹤；每個體素
沉積的能量 ÷ 光子能量 ＝ 點核（這個體素拿到第一次作用釋出能量的幾分之幾；包含散射光子、制動輻射、互毀光子沉積的）。
兩個網格疊起來：細的（0.5 mm、±5 cm）給 4 cm 以內、粗的（2 mm、±30 cm）給外面。

## 累積核（collapsed cone 用的形式）

核對光子方向軸對稱 → 依天頂角（相對光子方向）分成 `ZENITH_EDGES_DEG` 這幾個圓錐，每個圓錐算「半徑 r 以內沉積的
比例」CK_i(r)。半徑在水的等效距離（mm × g/cm³）上取 `RADII` 這組不等距的點（近處密、遠處疏）。
原點那個體素（方向不定）依立體角分給每個圓錐。

## 多能譜

射束的核 ＝ 各能量的核以 TERMA 的權重相加：w(E) ∝ Φ(E)·E·μ/ρ(E)（射束能譜在水中 `depth_mm` 深的那個能譜；
硬化讓深處的能譜偏高能）。快取在資料目錄（物理表或這個檔案的版本一改就重算）。
"""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
from typing import Any

import numpy as np

KERNELS_VERSION = 1
ENERGIES_MEV = (0.1, 0.2, 0.3, 0.5, 0.75, 1.0, 1.25, 1.5, 2.0, 2.5, 3.0, 4.0, 5.0, 6.0, 8.0, 10.0, 12.5, 15.0, 20.0)
ZENITH_EDGES_DEG = (0.0, 6.0, 12.0, 20.0, 30.0, 45.0, 60.0, 80.0, 100.0, 130.0, 180.0)
"""天頂角的圓錐邊界：前方的主核很窄，前面切細。10 個圓錐。"""
R0_MM = 0.5
NR = 256
R_MAX_MM = 600.0
H = math.log1p(R_MAX_MM / R0_MM) / (NR - 1)
RADII = R0_MM * np.expm1(H * np.arange(NR))
"""累積核取樣的等效距離（mm）：r_k ＝ r₀(e^{kh} − 1)，k ＝ 0…255 → 0、0.014、0.028…600 mm。GPU 用解析的反函數查表。"""
FINE = {"voxel_mm": 0.5, "half": 100, "histories": 4_000_000}
COARSE = {"voxel_mm": 2.0, "half": 150, "histories": 8_000_000}
STITCH_MM = 40.0


def _key(tb_info: dict[str, Any]) -> str:
    raw = json.dumps(
        {"v": KERNELS_VERSION, "e": ENERGIES_MEV, "z": ZENITH_EDGES_DEG, "nr": NR, "r0": R0_MM, "rmax": R_MAX_MM,
         "fine": FINE, "coarse": COARSE, "tables": tb_info.get("version"), "g4": tb_info.get("geant4")},
        sort_keys=True,
    )  # fmt: skip
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def _cumulative(edep: np.ndarray, voxel_mm: float, half: int, energy: float, r_max: float) -> np.ndarray:
    """一個網格的沉積 → (圓錐, RADII) 的累積比例（只算 r ≤ r_max 的體素）。原點體素依立體角分。"""
    n = 2 * half + 1
    c = ((np.arange(n) - half) * voxel_mm).astype(np.float32)
    r = np.sqrt(c[:, None, None] ** 2 + c[None, :, None] ** 2 + c[None, None, :] ** 2).ravel()
    z = np.broadcast_to(c[:, None, None], (n, n, n)).ravel()
    e = edep.ravel() / energy
    keep = r <= r_max
    r, e, z = r[keep], e[keep], z[keep]
    theta = np.degrees(np.arccos(np.clip(np.where(r > 0, z / np.maximum(r, 1e-12), 1.0), -1, 1)))
    edges = np.asarray(ZENITH_EDGES_DEG)
    cone = np.clip(np.searchsorted(edges, theta, side="right") - 1, 0, len(edges) - 2)
    out = np.zeros((len(edges) - 1, NR))
    centre = r == 0
    solid = -np.diff(np.cos(np.radians(edges))) / 2.0  # 每個圓錐佔的立體角比例
    e0 = float(e[centre].sum())
    for i in range(len(edges) - 1):
        sel = (cone == i) & ~centre
        order = np.argsort(r[sel])
        rr, cum = r[sel][order], np.cumsum(e[sel][order])
        idx = np.searchsorted(rr, RADII, side="right")
        out[i] = np.where(idx > 0, cum[np.maximum(idx - 1, 0)], 0.0) + e0 * solid[i]
    return out


def monoenergetic(tb: Any, energy: float, *, seed: int = 7) -> np.ndarray:
    """一個能量的累積核 (圓錐, RADII)：細網格到 `STITCH_MM`，外面接粗網格的增量。"""
    from ..gpumc import tables as tables_mod
    from ..gpumc import transport

    parts = []
    for spec in (FINE, COARSE):
        half, vox = int(spec["half"]), float(spec["voxel_mm"])
        n = 2 * half + 1
        mat = np.full((n, n, n), tables_mod.WATER, dtype=np.uint8)
        rho = np.ones((n, n, n), dtype=np.float32)
        corner = (-(half + 0.5) * vox,) * 3
        src = transport.Source(
            kind="kernel", origin=(0.0, 0.0, 0.0), direction=(0.0, 0.0, 1.0), ex=(1.0, 0.0, 0.0), ey=(0.0, 1.0, 0.0),
            hx=0.0, hy=0.0, energies_mev=[energy], weights=[1.0],
        )  # fmt: skip
        res = transport.simulate(tb, mat, rho, (vox,) * 3, corner, src, int(spec["histories"]), batches=4, seed=seed)
        parts.append(_cumulative(res.edep_mev, vox, half, energy, half * vox))
    fine, coarse = parts
    k = int(np.searchsorted(RADII, STITCH_MM))
    out = fine.copy()
    out[:, k:] = fine[:, k - 1 : k] + (coarse[:, k:] - coarse[:, k - 1 : k])
    return np.maximum.accumulate(out, axis=1)


def build(cache_dir: Path, tb: Any, *, progress: Any = None) -> dict[str, Any]:
    """全部能量的累積核（快取）：`{"energies": (ne,), "ck": (ne, 圓錐, NR), "radii": (NR,), "zenith_edges": …}`。"""
    cache_dir.mkdir(parents=True, exist_ok=True)
    path = cache_dir / f"cccs-kernels-{_key(tb.info)}.npz"
    if path.exists():
        z = np.load(path)
        return {k: z[k] for k in z.files}
    ck = []
    for i, e in enumerate(ENERGIES_MEV):
        if progress is not None:
            progress(i / len(ENERGIES_MEV))
        ck.append(monoenergetic(tb, e))
    doc = {
        "energies": np.asarray(ENERGIES_MEV),
        "ck": np.asarray(ck, dtype=np.float64),
        "radii": RADII,
        "zenith_edges": np.asarray(ZENITH_EDGES_DEG),
    }
    tmp = path.with_suffix(".tmp.npz")
    np.savez(tmp, **doc)
    tmp.replace(path)
    return doc


def water_mu_over_rho(tb: Any, energies: np.ndarray) -> np.ndarray:
    """水的光子總衰減係數 μ/ρ（mm²/g ×…：tables 的 1/mm ÷ 參考密度），用來算 TERMA 權重與硬化。"""
    from ..gpumc import tables as tables_mod

    total = tb.values[[0, 1, 2]].sum(axis=0)[tables_mod.WATER] / float(tb.rho_ref[tables_mod.WATER])
    return np.interp(np.log(energies), np.log(tb.energies), total)


def polyenergetic(
    kern: dict[str, Any], tb: Any, energies: np.ndarray, weights: np.ndarray, depth_mm: float
) -> np.ndarray:
    """射束能譜在水中 `depth_mm` 深處的 TERMA 權重 → 多能譜的累積核 (圓錐, NR)。各能量的核在 ln E 上線性內插。"""
    e = np.asarray(energies, dtype=np.float64)
    w = np.asarray(weights, dtype=np.float64)
    mu = water_mu_over_rho(tb, e)  # 1/mm at ρ = 1
    terma_w = w * e * mu * np.exp(-mu * depth_mm)
    terma_w = terma_w / terma_w.sum()
    le = np.log(kern["energies"])
    out = np.zeros(kern["ck"].shape[1:])
    for ei, wi in zip(e, terma_w, strict=True):
        x = float(np.clip(np.log(ei), le[0], le[-1]))
        j = int(np.clip(np.searchsorted(le, x) - 1, 0, len(le) - 2))
        f = (x - le[j]) / (le[j + 1] - le[j])
        out += wi * ((1 - f) * kern["ck"][j] + f * kern["ck"][j + 1])
    return out
