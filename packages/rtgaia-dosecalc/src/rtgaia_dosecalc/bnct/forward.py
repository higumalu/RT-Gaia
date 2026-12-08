"""BNCT 正向計畫的輔助：候選射束方向的快速估計與排序。

BNCT 的射束是固定的（病人去對射束口），能選的是方向、進皮膚的點、準直器到皮膚的距離。這裡用很粗的估計排序：

* 每個候選方向：從 target 中心往射源方向找身體最外面的點 ＝ 進皮膚的點；沿射束的密度加權深度
  （∫ρ ds）到 target 的中心與最深處。
* 熱中子的代用指標：示範分量圖的熱中子深度曲線（峰值 ＝ 1）在 target 最深處的值 —— 越大越好；
  器官則看射束範圍裡（開口邊緣的 erfc）最大的值 —— 越小越好。
* 準直器的空間：開口面（皮膚前 `gap_mm`、半徑 ＝ 開口半徑 ＋ 100 mm）跟身體重疊 → 標「會碰到」。

排序只是挑方向的起點：最終劑量一律用引擎算，照射量由處方與限制決定。
"""

from __future__ import annotations

from typing import Any

import numpy as np
from rtgaia_geom import Grid
from scipy.ndimage import binary_erosion
from scipy.special import erfc

from .component_maps import density_depth, density_from_hu, thermal_depth

BODY_HU = -400.0
COLLIMATOR_EXTRA_RADIUS_MM = 100.0
MAX_POINTS = 400
DEFAULT_DIRECTIONS = 48
THERMAL_PEAK = float(thermal_depth(np.array([1.92]))[0])


def fibonacci_directions(n: int) -> np.ndarray:
    i = np.arange(n) + 0.5
    phi = np.arccos(1 - 2 * i / n)
    theta = np.pi * (1 + 5**0.5) * i
    return np.stack([np.cos(theta) * np.sin(phi), np.sin(theta) * np.sin(phi), np.cos(phi)], axis=1)


def _subsample(points: np.ndarray, n: int = MAX_POINTS) -> np.ndarray:
    if len(points) <= n:
        return points
    idx = np.linspace(0, len(points) - 1, n).astype(int)
    return points[idx]


def _points(mask: np.ndarray, grid: Grid) -> np.ndarray:
    kk, jj, ii = np.nonzero(mask)
    return grid.index_to_world(np.stack([ii, jj, kk], axis=1).astype(np.float64))


def entry_point(body: np.ndarray, grid: Grid, centre: np.ndarray, direction: np.ndarray) -> tuple[np.ndarray, float]:
    """從 `centre` 往射源（−direction）走，身體最外面的點（進皮膚的點）與它到 `centre` 的距離（mm）。"""
    u = direction / np.linalg.norm(direction)
    step = 0.5 * min(grid.spacing)
    diag = float(np.linalg.norm(np.asarray(grid.size) * np.asarray(grid.spacing)))
    t = np.arange(0.0, diag, step)
    p = centre[None, :] - t[:, None] * u[None, :]
    idx = np.rint(grid.world_to_index(p)).astype(int)
    size = np.asarray(grid.size)
    ok = np.all((idx >= 0) & (idx < size), axis=1)
    inside = np.zeros(len(t), dtype=bool)
    inside[ok] = body[idx[ok, 2], idx[ok, 1], idx[ok, 0]]
    if not inside.any():
        return centre.copy(), 0.0
    last = int(np.nonzero(inside)[0].max())
    return p[last], float(t[last])


def nearest_skin_direction(body: np.ndarray, grid: Grid, centre: np.ndarray) -> np.ndarray | None:
    """離 target 中心最近的皮膚點 → 射束方向（皮膚點 → 中心）。"""
    surface = body & ~binary_erosion(body)
    pts = _points(surface, grid)
    if not len(pts):
        return None
    d = np.linalg.norm(pts - centre, axis=1)
    p = pts[int(np.argmin(d))]
    v = centre - p
    n = float(np.linalg.norm(v))
    return v / n if n > 0 else None


def _lateral(points: np.ndarray, entry: np.ndarray, u: np.ndarray, aperture_mm: float, depth_mm: np.ndarray) -> Any:
    rel = points - entry
    t = rel @ u
    r = np.linalg.norm(rel - t[:, None] * u[None, :], axis=1)
    sigma = 3.0 + 0.25 * depth_mm
    return 0.5 * erfc((r - 0.5 * aperture_mm) / (np.sqrt(2.0) * sigma)), r


def rank_directions(
    hu: np.ndarray, grid: Grid, target: np.ndarray, oars: dict[str, np.ndarray], *, aperture_mm: float,
    gap_mm: float, body: np.ndarray | None = None, n_directions: int = DEFAULT_DIRECTIONS,
    extra_directions: list[np.ndarray] | None = None, keep: int = 8,
) -> list[dict[str, Any]]:  # fmt: skip
    """候選方向（`n_directions` 個均勻分布 ＋ 最近皮膚 ＋ `extra_directions`）的估計，
    照 target 的熱中子代用指標排序。"""
    body = (hu > BODY_HU) if body is None else body
    tpts = _points(target, grid)
    if not len(tpts):
        raise ValueError("target 是空的")
    centre = tpts.mean(axis=0)
    tpts = _subsample(tpts)
    opts = {k: _subsample(_points(m, grid)) for k, m in oars.items() if m.any()}
    rho = density_from_hu(hu)
    body_pts = _points(body & ~binary_erosion(body, iterations=1), grid)
    dirs: list[tuple[str, np.ndarray]] = [("sphere", d) for d in fibonacci_directions(n_directions)]
    near = nearest_skin_direction(body, grid, centre)
    if near is not None:
        dirs.insert(0, ("nearest_skin", near))
    for d in extra_directions or []:
        dirs.insert(0, ("given", np.asarray(d, dtype=np.float64) / np.linalg.norm(d)))
    out = []
    for kind, u in dirs:
        entry, geo = entry_point(body, grid, centre, u)
        wet_t = density_depth(rho, grid, tpts, u)
        lat_t, r_t = _lateral(tpts, entry, u, aperture_mm, wet_t)
        th_t = thermal_depth(wet_t / 10.0) / THERMAL_PEAK * lat_t
        oar_rows = []
        for name, p in opts.items():
            wet_o = density_depth(rho, grid, p, u)
            lat_o, _ = _lateral(p, entry, u, aperture_mm, wet_o)
            th_o = thermal_depth(wet_o / 10.0) / THERMAL_PEAK * lat_o
            oar_rows.append({"name": name, "thermal_max": float(th_o.max())})
        # 準直器：開口面在皮膚前 gap，面內（半徑 ＝ 開口半徑 ＋ 100 mm）有身體 → 會碰到
        rel = body_pts - entry
        t = rel @ u
        r = np.linalg.norm(rel - t[:, None] * u[None, :], axis=1)
        face = r <= 0.5 * aperture_mm + COLLIMATOR_EXTRA_RADIUS_MM
        protrusion = float(max(0.0, -t[face].min())) if face.any() else 0.0  # 身體往射源那側凸出多少
        clearance = gap_mm - protrusion
        out.append({
            "kind": kind,
            "direction_lps": [float(x) for x in u],
            "entry_lps": [float(x) for x in entry],
            "isocentre_lps": [float(x) for x in centre],
            "depth_mm": geo,
            "wet_centre_mm": float(density_depth(rho, grid, centre[None, :], u)[0]),
            "wet_deepest_mm": float(wet_t.max()),
            "target_thermal_min": float(th_t.min()),
            "target_thermal_mean": float(th_t.mean()),
            "target_radius_mm": float(r_t.max()),
            "covered": bool(r_t.max() <= 0.5 * aperture_mm),
            "oars": oar_rows,
            "oar_thermal_max": max((o["thermal_max"] for o in oar_rows), default=0.0),
            "collimator_clearance_mm": clearance,
            "collision": bool(clearance < 0),
        })  # fmt: skip
    out.sort(key=lambda c: (c["collision"], -c["target_thermal_min"], c["oar_thermal_max"]))
    return out[:keep]
