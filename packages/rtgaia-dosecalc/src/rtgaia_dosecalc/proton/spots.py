"""IMPT 的 spot 擺放：target（＋ 邊距）在射束方向看過去的每一條射線上的 WEPL 範圍 → 能量層與每層的 spot。

* **側向**：等中心平面上的方格（間距 `spacing_mm`，以 target 投影的中心為原點）；一個格點離 target 的投影
  ≤ 側向邊距（穩健最佳化時再加擺位誤差）就放 spot。
* **深度**：每個格點看它附近（半個間距內）的 target 點，WEPL 的最小與最大 → 近端 w_lo ＝ w_min ×（1 − 射程誤差）−
  近端邊距、遠端 w_hi ＝ w_max ×（1 ＋ 射程誤差）＋ 遠端邊距。
* **能量層**：從最深的 w_hi 開始，R80 ＝ 那個深度的能量；下一層往淺處移「布拉格峰寬（R80 與近端 80 % 的距離）×
  `layer_factor`」，直到涵蓋最淺的 w_lo。一層的 spot ＝ R80 落在 [w_lo − 半層距, w_hi ＋ 半層距] 的格點。
* **range shifter**：最淺的層低於機器最低能量 → 整個射束加上機器設定檔裡夠厚的最薄那片（WET 加到每層的深度上）；
  snout（range shifter 掛在上面）收到病人表面上游 `SNOUT_CLEARANCE_MM`。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

import numpy as np
from scipy.spatial import cKDTree

from .beam_model import ProtonBeamModel
from .machine import IonMachine
from .pencil import BeamGeometry, FanGrid, Kernels, SpotLayer, energy_for_r80, r80_mm

SNOUT_CLEARANCE_MM = 30.0
MIN_LAYER_STEP_MM = 2.0
MAX_LAYERS = 120


@dataclass
class PlacedBeam:
    geom: BeamGeometry
    layers: list[SpotLayer]
    snout_mm: float
    range_shifter: dict[str, Any] | None
    """`{id, wet_mm, isocenter_distance_mm}`；None ＝ 沒有。"""
    info: dict[str, Any] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)

    @property
    def n_spots(self) -> int:
        return int(sum(lay.xy.shape[0] for lay in self.layers))


def peak_width_mm(kernels: Kernels, nominal: float) -> float:
    """布拉格峰在水中的寬度：R80 與近端 80 % 之間（核的 IDD）。"""
    k = kernels.at(nominal)
    idd = np.asarray(k.idd, dtype=np.float64)
    p = int(np.argmax(idd))
    below = np.flatnonzero(idd[:p] < 0.8 * idd[p])
    w_prox = (below[-1] + 1.5) * k.dw if len(below) else 0.0
    return max(k.r80 - w_prox, MIN_LAYER_STEP_MM)


def surface_mm(fan: FanGrid, threshold: float = 0.1) -> float:
    """射束網格裡最上游的身體表面（距等中心，上游為正）：SPR 累積開始增加的地方。"""
    w = fan.wepl
    step = np.diff(w, axis=0, prepend=w[:1])
    hit = np.flatnonzero((step > threshold * fan.dz).any(axis=(1, 2)))
    if not len(hit):
        return 0.0
    return -(fan.z0 + (hit[0] + 0.5) * fan.dz)


def place(model: ProtonBeamModel, machine: IonMachine, kernels: Kernels, geom: BeamGeometry, fan: FanGrid,
          target_lps: np.ndarray, *, spacing_mm: float = 5.0, layer_factor: float = 1.0, lateral_margin_mm: float = 5.0,
          distal_margin_mm: float = 3.0, proximal_margin_mm: float = 3.0, range_pct: float = 0.0,
          ) -> PlacedBeam:  # fmt: skip
    """`target_lps`：target 體素的中心（LPS）。`fan` 要涵蓋 target 的投影 ＋ 邊距。"""
    notes: list[str] = []
    xyz = geom.to_beam(target_lps)
    X, Y = geom.fan(xyz)
    w = fan.sample(X, Y, xyz[:, 2])
    ok = np.isfinite(w)
    X, Y, w = X[ok], Y[ok], w[ok]
    if not len(w):
        raise ValueError("target is outside the beam's WEPL grid")
    cx, cy = float(np.mean(X)), float(np.mean(Y))
    reach = lateral_margin_mm + 0.5 * spacing_mm
    half = max(float(np.abs(X - cx).max()), float(np.abs(Y - cy).max())) + reach + spacing_mm
    n = int(math.ceil(half / spacing_mm))
    gx, gy = np.meshgrid(cx + spacing_mm * np.arange(-n, n + 1), cy + spacing_mm * np.arange(-n, n + 1), indexing="xy")
    grid = np.stack([gx.ravel(), gy.ravel()], axis=1)
    tree = cKDTree(np.stack([X, Y], axis=1))
    lo = np.full(len(grid), np.inf)
    hi = np.full(len(grid), -np.inf)
    for i, idx in enumerate(tree.query_ball_point(grid, r=reach)):
        if idx:
            ww = w[idx]
            lo[i], hi[i] = float(ww.min()), float(ww.max())
    keep = np.isfinite(lo)
    grid, lo, hi = grid[keep], lo[keep], hi[keep]
    r = range_pct / 100.0
    w_lo = np.maximum(lo * (1 - r) - proximal_margin_mm, 0.0)
    w_hi = hi * (1 + r) + distal_margin_mm
    e_min, e_max = machine.energy_min_mev, machine.energy_max_mev
    m_lo = max(e_min, min(lay.nominal_mev for lay in model.layers))
    m_hi = min(e_max, max(lay.nominal_mev for lay in model.layers))
    r_min, r_max = r80_mm(model, m_lo), r80_mm(model, m_hi)
    rs: dict[str, Any] | None = None
    wet = 0.0
    need = r_min - float(w_lo.min())
    if need > 0:
        cands = sorted(machine.range_shifters, key=lambda s: s.wet_mm)
        pick = next((s for s in cands if s.wet_mm >= need), cands[-1] if cands else None)
        if pick is None:
            notes.append(f"the shallowest target depth needs a range shifter ({need:.0f} mm) but the machine has none")
        else:
            wet = float(pick.wet_mm)
            if wet < need:
                notes.append(f"the thickest range shifter ({wet:g} mm) does not reach the shallowest target depth")
    if float(w_hi.max()) + wet > r_max:
        notes.append(f"the deepest target depth ({float(w_hi.max()):.0f} mm WET) is beyond the highest energy")
    surf = surface_mm(fan)
    snout = float(np.clip(math.ceil(surf + SNOUT_CLEARANCE_MM), *(machine.snout_range_mm or (100.0, 500.0))))
    if wet > 0:
        rs = {"id": next(s.id for s in machine.range_shifters if s.wet_mm == wet), "wet_mm": wet,
              "isocenter_distance_mm": snout}  # fmt: skip
    layers: list[SpotLayer] = []
    depth = float(w_hi.max())
    floor = float(w_lo.min())
    while len(layers) < MAX_LAYERS:
        e = energy_for_r80(model, depth + wet, m_lo, m_hi)
        step = layer_factor * peak_width_mm(kernels, e)
        sel = (depth >= w_lo - 0.5 * step) & (depth <= w_hi + 0.5 * step)
        if sel.any():
            layers.append(SpotLayer(round(e, 2), grid[sel].copy(), wet, snout if wet > 0 else 0.0,
                                    rs["id"] if rs else ""))  # fmt: skip
        if depth - step < floor - 0.5 * step or e <= m_lo + 1e-6:
            break
        depth -= step
    hx, hy = machine.scan_half_mm
    outside = sum(int(((np.abs(lay.xy[:, 0]) > hx) | (np.abs(lay.xy[:, 1]) > hy)).sum()) for lay in layers)
    if outside:
        notes.append(f"{outside} spots are outside the scan field and were dropped")
        layers = [SpotLayer(lay.nominal_mev, lay.xy[(np.abs(lay.xy[:, 0]) <= hx) & (np.abs(lay.xy[:, 1]) <= hy)],
                            lay.rs_wet_mm, lay.rs_iso_distance_mm, lay.rs_id) for lay in layers]  # fmt: skip
    layers = [lay for lay in layers if lay.xy.shape[0]]
    info = {"columns": int(len(grid)), "layers": len(layers), "spots": int(sum(lay.xy.shape[0] for lay in layers)),
            "energy_mev": [min((lay.nominal_mev for lay in layers), default=0.0),
                           max((lay.nominal_mev for lay in layers), default=0.0)],
            "target_wepl_mm": [round(float(lo.min()), 1), round(float(hi.max()), 1)],
            "range_shifter": rs, "snout_mm": snout, "spacing_mm": spacing_mm, "layer_factor": layer_factor}  # fmt: skip
    return PlacedBeam(geom=geom, layers=layers, snout_mm=snout, range_shifter=rs, info=info, notes=notes)
