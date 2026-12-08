"""BNCT 驗證用的體素假體（假體座標：角在原點、射束沿 +z）。

* `water_box`：均勻水（或其他組成）箱，射源圓盤貼在前表面中央。
* `snyder_head`：修改的 Snyder 頭（Goorley 2002 的方程式自己重建）：腦橢球 (x/6)² ＋ (y/9)² ＋ ((z−1)/6.5)² ≤ 1、
  顱骨外緣 (x/6.8)² ＋ (y/9.8)² ＋ (z/8.3)² ≤ 1、皮膚外緣 (x/7.3)² ＋ (y/10.3)² ＋ (z/8.8)² ≤ 1（cm，頭的座標），
  ICRU 46 的腦、顱骨、皮膚組成；外面是空氣。射束從側面（頭的 x 軸）入射：頭的 x 對到假體的 z。
* `vacuum_slab`：射源後面一層真空，量出口的通量（射源取樣的檢查）。
"""

from __future__ import annotations

import numpy as np

from . import materials
from .g4run import Placement, VoxelPhantom


def water_box(size_mm: tuple[float, float, float] = (200.0, 200.0, 200.0),
              spacing_mm: tuple[float, float, float] = (5.0, 10.0, 10.0), *, tissue: str = "water",
              boron_ppm: float = 0.0, gap_mm: float = 1.0) -> tuple[VoxelPhantom, Placement]:  # fmt: skip
    """`size_mm` ＝ (x, y, z)；`spacing_mm` ＝ (dz, dy, dx)。射源在前表面前 `gap_mm`。"""
    dz, dy, dx = spacing_mm
    shape = (int(round(size_mm[2] / dz)), int(round(size_mm[1] / dy)), int(round(size_mm[0] / dx)))
    ph = VoxelPhantom(shape, spacing_mm, [materials.tissue(tissue, boron_ppm=boron_ppm)], np.zeros(shape))
    return ph, Placement((shape[2] * dx / 2, shape[1] * dy / 2, -gap_mm))


def snyder_head(spacing_mm: float = 5.0, *, boron_ppm: float = 0.0, gap_mm: float = 1.0,
                margin_mm: float = 10.0) -> tuple[VoxelPhantom, Placement, dict[str, np.ndarray]]:  # fmt: skip
    """→ (假體, 射源位置, 各組織的遮罩)。假體座標 (X, Y, Z) ＝ 頭的 (y, z, x)：射束沿頭的 x 軸從 −x 那一側進來。"""
    half = np.array([103.0, 88.0, 73.0]) + margin_mm  # 假體的 X、Y、Z 半長 ＝ 頭的 y、z、x
    n = np.ceil(2 * half / spacing_mm).astype(int)
    nx, ny, nz = (int(v) for v in n)
    x = (np.arange(nx) + 0.5) * spacing_mm - nx * spacing_mm / 2  # 頭的 y
    y = (np.arange(ny) + 0.5) * spacing_mm - ny * spacing_mm / 2  # 頭的 z
    z = (np.arange(nz) + 0.5) * spacing_mm - nz * spacing_mm / 2  # 頭的 x
    hz, hy, hx = np.meshgrid(z, y, x, indexing="ij")  # (nz, ny, nx)：hz ＝ 頭 x、hy ＝ 頭 z、hx ＝ 頭 y
    cm = 10.0
    brain = (hz / (6.0 * cm)) ** 2 + (hx / (9.0 * cm)) ** 2 + ((hy - 1.0 * cm) / (6.5 * cm)) ** 2 <= 1.0
    skull = (hz / (6.8 * cm)) ** 2 + (hx / (9.8 * cm)) ** 2 + (hy / (8.3 * cm)) ** 2 <= 1.0
    skin = (hz / (7.3 * cm)) ** 2 + (hx / (10.3 * cm)) ** 2 + (hy / (8.8 * cm)) ** 2 <= 1.0
    idx = np.zeros((nz, ny, nx), dtype=np.uint16)  # 0 ＝ 空氣
    idx[skin] = 1
    idx[skull] = 2
    idx[brain] = 3
    mats = [materials.tissue("air"), materials.tissue("skin", boron_ppm=boron_ppm),
            materials.tissue("skull", boron_ppm=boron_ppm), materials.tissue("brain", boron_ppm=boron_ppm)]  # fmt: skip
    ph = VoxelPhantom((nz, ny, nx), (spacing_mm, spacing_mm, spacing_mm), mats, idx)
    # 皮膚在射束軸上的入射點：頭 x ＝ −7.3 cm → 假體 z ＝ nz·s/2 − 73
    z_skin = nz * spacing_mm / 2 - 73.0
    place = Placement((nx * spacing_mm / 2, ny * spacing_mm / 2, z_skin - gap_mm))
    return ph, place, {"brain": brain & (idx == 3), "skull": idx == 2, "skin": idx == 1}


def vacuum_slab(radius_mm: float, thickness_mm: float = 1.0,
                spacing_mm: float = 10.0) -> tuple[VoxelPhantom, Placement]:  # fmt: skip
    """射源正後面一層真空（側向比射源大）：每個射源粒子的 track-length 通量 ＝ 出口的通量。"""
    n = int(np.ceil(2 * (radius_mm + 20.0) / spacing_mm))
    ph = VoxelPhantom((1, n, n), (thickness_mm, spacing_mm, spacing_mm), [materials.vacuum()], np.zeros((1, n, n)))
    return ph, Placement((n * spacing_mm / 2, n * spacing_mm / 2, -1e-3))
