"""電子射束在病人上的劑量：RTPLAN 的電子射束（施源器、cutout、角度、MU）在病人 CT 上用 GPU Monte Carlo 算。

* 射束模型：`electron_beam` 的示範模型（每個標稱能量一組）；一台機器的全部能量合成一個射束模型（`beam_model`）。
* 幾何：每個射束一個沿射束軸的網格 —— x、y 跟 BLD 座標一樣（等中心平面上的 cutout 輪廓直接用），z 從射源往下。
  上面是 cutout 板（`cutout_plate`：材質、厚度、位置照計畫寫的，沒寫的用射束模型的 95 cm、13 mm Cerrobend；開口照
  計畫的輪廓縮到板的位置，發散的邊每一層各自縮），下面是病人（CT 的密度與材質重取樣到 2 × 2 × 1 mm）。
  射源跟水假體的擬合一樣：點射源瞄準開口外框 ＋ 邊距、進網格時加角分佈、光子污染。
  算完內插回劑量網格（空氣不參與內插）。
* MU：參考條件（10 × 10 施源器、SSD 100、水中中心軸最大劑量）1 MU ＝ 0.01 Gy → 每 MU、瞄準平面上每 mm² 的入射
  粒子數。射源到 cutout 的通量跟開口無關，所以 cutout 的輸出因子（小開口側向不平衡）、SSD 的變化由模擬自然得到；
  不同施源器本身的散射差異不在模型裡。
"""

from __future__ import annotations

import hashlib
import json
import math
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
from rtgaia_geom import Grid
from scipy.ndimage import map_coordinates

from . import electron_beam as eb
from .ct_calibration import PHOTON_IMPLANT_BASE, convert, with_material_override
from .delivery import Beam, ControlPoint, bld_to_lps
from .package import CalcInput, CalcResult

ENGINE_VERSION = "rtgaia-gpumc-electron 1"
MODEL_ID = "demo-electron-versahd"
MODEL_NAME = "Demo electrons 6-15 MeV (Versa HD public data)"
GY_PER_MU = 0.01
REFERENCE_FIELD_MM = 100.0
CALIBRATION_HISTORIES = 20_000_000
DEFAULT_HISTORIES = 40_000_000
"""整份計畫的電子數（依 MU 分給各射束）；光子污染另外同樣數目。"""
MIN_HISTORIES_PER_BEAM = 1_000_000
BATCHES = 10
PATIENT_DENSITY = 0.4
"""g/cm³：高於這個的算病人（找皮膚、決定網格深度）。"""
MAX_DEPTH_MM = 300.0
"""網格到皮膚下幾 mm 為止（更深的只剩幾 % 的光子污染）。"""
MAX_VOXELS = 40_000_000
ENERGY_TOL_MEV = 0.01
SSD_NOTE_MM = 5.0
COMPONENTS = ("electrons", "photon_contamination")
"""依來源分解（選項 `decompose`）：射源的電子（含它們在病人體內產生的制動輻射）與光子污染。"""
AIR_DENSITY_LIMIT = 0.02
"""跟光子引擎一樣：低於這個密度的體素不報劑量，也不參與內插回劑量網格。"""

NOTES = [
    "電子射束模型是示範用（擬合自 Narayanasamy 2016 的 Versa HD 公開資料），不代表任何一台機器",
    "沒有施源器的散射：不同施源器的輸出差異與施源器內壁散射的電子都沒有算",
    "只算射束周圍（開口外約 4 cm）與皮膚下 30 cm 以內；範圍外的劑量是 0",
    "只在身體與體外的實體物件（CT > −600：床、面罩、頭枕）報劑量，其他當空氣",
]


class ElectronPlanError(ValueError):
    pass


# ── 射束模型 ────────────────────────────────────────────────────────────────────


def beam_model() -> dict[str, Any]:
    """內建的示範電子模型（全部能量）：`params` 是 {"9" → `ElectronModel` 的 JSON}。"""
    models = eb.builtin_models()
    return {
        "model_id": MODEL_ID,
        "name": MODEL_NAME,
        "demo": True,
        "radiation_type": "ELECTRON",
        "energy_mv": sorted(models),
        "fluence_mode": "ELECTRON",
        "params": {f"{e:g}": m.to_json() for e, m in sorted(models.items())},
        "calibration": {"gy_per_mu": GY_PER_MU, "field_mm": REFERENCE_FIELD_MM, "ssd_mm": 1000.0, "depth": "dmax"},
        "reference": "Narayanasamy et al. 2016 (Elekta Versa HD electron commissioning data, CC BY 3.0)",
    }


def model_for(energy_mev: float, model_id: str | None = None) -> tuple[dict[str, Any] | None, str | None]:
    if model_id is not None and model_id != MODEL_ID:
        return None, f"沒有電子射束模型 {model_id}"
    m = beam_model()
    if _key(m, energy_mev) is None:
        have = "／".join(f"{e:g}" for e in m["energy_mv"])
        return None, f"標稱能量 {energy_mev:g} MeV：示範電子模型只有 {have} MeV"
    return m, None


def _key(model: dict[str, Any], energy_mev: float) -> str | None:
    return next((k for k in model["params"] if abs(float(k) - energy_mev) <= ENERGY_TOL_MEV), None)


def electron_model(model: dict[str, Any], energy_mev: float) -> eb.ElectronModel:
    key = _key(model, energy_mev)
    if key is None:
        raise ElectronPlanError(f"射束模型沒有 {energy_mev:g} MeV")
    return eb.ElectronModel.from_json(model["params"][key])


# ── MU 校正 ─────────────────────────────────────────────────────────────────────


def calibration(model: eb.ElectronModel, tb: Any, names: list[str], cache_dir: Path) -> dict[str, Any]:
    """參考條件下每 MU、瞄準平面（距射源 `ssd_mm`）每 mm² 的入射電子數。快取（模型或引擎一改就重算）。"""
    doc_model = json.dumps(model.to_json(), sort_keys=True).encode("utf-8")
    digest = hashlib.sha256(doc_model).hexdigest()[:16]
    key = f"electron-{model.nominal_mev:g}-{digest}-{ENGINE_VERSION.replace(' ', '_')}"
    cache_dir.mkdir(parents=True, exist_ok=True)
    cached = cache_dir / f"{key}.json"
    if cached.exists():
        return dict(json.loads(cached.read_text(encoding="utf-8")))
    t0 = time.time()
    geo = model.geometry
    depth = float(np.ceil((model.nominal_mev * 7.0 + 30.0) / 10.0) * 10.0)
    ph = eb.phantom(names, REFERENCE_FIELD_MM, depth, geo)
    lines, w = eb.spectrum_lines(model)
    de, _ = eb.simulate(tb, ph, lines, w, "electron", model.angular_sigma_rad, CALIBRATION_HISTORIES, seed=101)
    pl, pw = eb.kramers_lines(model.photon_emax_mev)
    dg, _ = eb.simulate(tb, ph, pl, pw, "photon", 0.0, CALIBRATION_HISTORIES, seed=102)
    pdd = eb.central_axis(de + model.photon_weight * dg, geo.voxel_xy_mm, 10.0)
    smooth = np.convolve(pdd, np.ones(5) / 5, mode="same")
    j = int(np.argmax(smooth[2:-2])) + 2
    per_mu = GY_PER_MU / float(smooth[j])
    doc = {
        "nominal_mev": model.nominal_mev,
        "engine_version": ENGINE_VERSION,
        "histories": CALIBRATION_HISTORIES,
        "dmax_mm": (j + 0.5) * geo.voxel_z_mm,
        "dose_per_electron_gy": float(smooth[j]),
        "electrons_per_mu": per_mu,
        "electrons_per_mu_mm2": per_mu / (2 * ph.aim_half_mm) ** 2,
        "seconds": round(time.time() - t0, 1),
    }
    cached.write_text(json.dumps(doc), encoding="utf-8")
    return doc


# ── 沿射束軸的網格 ──────────────────────────────────────────────────────────────


def inside_polygon(x: np.ndarray, y: np.ndarray, poly: np.ndarray) -> np.ndarray:
    """點在多邊形裡（奇偶規則）。"""
    inside = np.zeros(np.broadcast(x, y).shape, dtype=bool)
    n = len(poly)
    for i in range(n):
        x1, y1 = poly[i]
        x2, y2 = poly[(i + 1) % n]
        if y1 == y2:
            continue
        cross = ((y1 > y) != (y2 > y)) & (x < (x2 - x1) * (y - y1) / (y2 - y1) + x1)
        inside ^= cross
    return inside


LEAD_IDS = ("LEAD", "PB")
CERROBEND_IDS = ("CERRO", "LIPOWITZ", "MCP", "WOOD", "LOW MELT", "LOWMELT", "ALLOY", "BISMUTH")
PLATE_DENSITY = {"cerrobend": eb.CERROBEND[1], "lead": eb.LEAD[1]}
PLANE_NOTE_MM = 30.0
"""cutout 的位置跟射束模型的（擬合時的位置）差超過這個就備註。"""


@dataclass
class Plate:
    material: str
    """`cerrobend` ／ `lead`（`electron_beam.EXTRA` 的名稱）。"""
    thickness_mm: float
    lower_mm: float
    """板下表面距射源。"""
    divergent: bool
    notes: list[str]


def cutout_plate(beam: Beam, geo: eb.Geometry) -> Plate:
    """計畫的 cutout → 板。`BlockThickness`、`SourceToBlockTrayDistance` ＋ `BlockMountingPosition`（PATIENT_SIDE：
    板在托架下面）、`MaterialID`（鉛或低熔點合金）；沒寫的用射束模型的幾何。"""
    c = beam.cutout or {}
    notes: list[str] = []
    mid = str(c.get("material_id") or "").upper()
    if any(k in mid for k in LEAD_IDS):
        material = "lead"
    elif any(k in mid for k in CERROBEND_IDS):
        material = "cerrobend"
    else:
        material = "cerrobend"
        if beam.cutout is not None:
            notes.append(f"{beam.name}：cutout 的材質「{c.get('material_id') or '（沒寫）'}」不認得：當成 Cerrobend")
    thickness = float(c.get("thickness_mm") or 0.0) or geo.plate_mm
    tray = c.get("tray_mm")
    if tray:
        lower = float(tray) + (thickness if c.get("mounting") == "PATIENT_SIDE" else 0.0)
    else:
        lower = geo.cutout_plane_mm
    if abs(lower - geo.cutout_plane_mm) > PLANE_NOTE_MM:
        notes.append(f"{beam.name}：cutout 下緣距射源 {lower:.0f} mm，射束模型是在 {geo.cutout_plane_mm:.0f} mm 擬合的")
    return Plate(material, thickness, lower, bool(c.get("divergent", True)), notes)


@dataclass
class BeamGrid:
    mat: np.ndarray
    rho: np.ndarray
    spacing: tuple[float, float, float]
    corner: tuple[float, float, float]
    """網格外緣角（x、y 是 BLD 的 mm；z ＝ 0 是網格上緣）。"""
    top_mm: float
    """射源到網格上緣的距離。"""
    rotation: np.ndarray
    """BLD → LPS。"""
    iso: np.ndarray
    sad_mm: float
    aim_half_mm: tuple[float, float]
    """瞄準矩形的半寬（距射源 `sad_mm` 的平面）。"""
    ssd_mm: float | None
    """中心軸上量到的 SSD（中心軸沒打到病人是 None）。"""
    plate: Plate | None = None

    def to_lps(self, u: np.ndarray, v: np.ndarray, w: np.ndarray) -> np.ndarray:
        """射束座標（BLD 的 x、y，距射源 w）→ LPS，(..., 3)。"""
        q = np.stack(np.broadcast_arrays(u, v, self.sad_mm - w), axis=-1)
        return q @ self.rotation.T + self.iso


def _sample(values: np.ndarray, ct_grid: Grid, p: np.ndarray, order: int, cval: float) -> np.ndarray:
    w2i = ct_grid.world_to_index_matrix
    idx = p.reshape(-1, 3) @ w2i[:3, :3].T + w2i[:3, 3]
    out = map_coordinates(values, [idx[:, 2], idx[:, 1], idx[:, 0]], order=order, mode="constant", cval=cval,
                          prefilter=False)  # fmt: skip
    return out.reshape(p.shape[:-1])


def beam_grid(beam: Beam, model: eb.ElectronModel, rho_ct: np.ndarray, mat_ct: np.ndarray, ct_grid: Grid,
              names: list[str]) -> BeamGrid:  # fmt: skip
    geo = model.geometry
    cp = beam.control_points[0]
    rot = bld_to_lps(cp.gantry_deg, cp.collimator_deg, cp.couch_deg, beam.patient_position)
    iso = np.asarray(beam.isocenter_lps, dtype=np.float64)
    sad = float(beam.sad_mm)
    poly = np.asarray(beam.aperture_mm, dtype=np.float64)
    plate = cutout_plate(beam, geo)
    hole = poly * plate.lower_mm / sad
    top = plate.lower_mm - plate.thickness_mm - geo.air_above_mm
    probe = BeamGrid(np.empty(0), np.empty(0), (0, 0, 0), (0, 0, 0), top, rot, iso, sad, (0, 0), None)
    # 先粗看開口範圍裡病人在哪（皮膚、出口）：決定網格的深度
    xs = np.linspace(poly[:, 0].min(), poly[:, 0].max(), 15)
    ys = np.linspace(poly[:, 1].min(), poly[:, 1].max(), 15)
    xx, yy = np.meshgrid(xs, ys, indexing="xy")
    keep = inside_polygon(xx, yy, poly) | (np.abs(xx) + np.abs(yy) == 0)
    ws = np.arange(top, sad + 600.0, 2.5)
    p = probe.to_lps(xx[keep][None, :] * ws[:, None] / sad, yy[keep][None, :] * ws[:, None] / sad, ws[:, None])
    body = _sample(rho_ct, ct_grid, p, 1, 0.0) > PATIENT_DENSITY
    hit = np.flatnonzero(body.any(axis=1))
    if not len(hit):
        raise ElectronPlanError(f"{beam.name}：射束沒有打到病人（開口範圍裡沒有 CT 的身體）")
    w_skin, w_exit = float(ws[hit[0]]), float(ws[hit[-1]])
    if w_skin <= plate.lower_mm:
        raise ElectronPlanError(
            f"{beam.name}：病人表面（距射源 {w_skin:.0f} mm）比 cutout（{plate.lower_mm:.0f} mm）還高："
            "會撞到施源器"
        )
    w_end = min(w_exit + 10.0, w_skin + MAX_DEPTH_MM)
    vxy, vz = geo.voxel_xy_mm, geo.voxel_z_mm
    half_x = math.ceil((np.abs(poly[:, 0]).max() * w_end / sad + geo.lateral_margin_mm) / vxy) * vxy
    half_y = math.ceil((np.abs(poly[:, 1]).max() * w_end / sad + geo.lateral_margin_mm) / vxy) * vxy
    nx, ny = int(round(2 * half_x / vxy)), int(round(2 * half_y / vxy))
    nz = int(math.ceil((w_end - top) / vz))
    if nx * ny * nz > MAX_VOXELS:
        raise ElectronPlanError(f"{beam.name}：射束的計算網格太大（{nx * ny * nz:,} 個體素）")
    u = (np.arange(nx) + 0.5) * vxy - half_x
    v = (np.arange(ny) + 0.5) * vxy - half_y
    uu, vv = np.meshgrid(u, v, indexing="xy")
    mat = np.zeros((nz, ny, nx), dtype=np.uint8)
    rho = np.zeros((nz, ny, nx), dtype=np.float32)
    for k in range(nz):
        p = probe.to_lps(uu, vv, np.full(uu.shape, top + (k + 0.5) * vz))
        rho[k] = _sample(rho_ct, ct_grid, p, 1, eb.AIR[1])
        mat[k] = np.rint(_sample(mat_ct.astype(np.float32), ct_grid, p, 0, 0.0)).astype(np.uint8)
    wz = top + (np.arange(nz) + 0.5) * vz
    index = names.index(plate.material)
    for k in np.flatnonzero((wz > plate.lower_mm - plate.thickness_mm) & (wz < plate.lower_mm)):
        scale = (wz[k] if plate.divergent else plate.lower_mm) / sad
        opening = inside_polygon(uu, vv, poly * scale)
        mat[k][~opening] = index
        rho[k][~opening] = PLATE_DENSITY[plate.material]
    axis = rho[:, ny // 2 - 1 : ny // 2 + 1, nx // 2 - 1 : nx // 2 + 1].mean(axis=(1, 2)) > PATIENT_DENSITY
    axis &= wz > plate.lower_mm
    ssd = float(wz[np.argmax(axis)] - vz / 2) if axis.any() else None
    aim = tuple(float((np.abs(hole[:, i]).max() + geo.aim_margin_mm) * sad / plate.lower_mm) for i in (0, 1))
    return BeamGrid(mat, rho, (vxy, vxy, vz), (-half_x, -half_y, 0.0), top, rot, iso, sad, aim, ssd,  # type: ignore[arg-type]
                    plate)  # fmt: skip


def to_dose_grid(values: list[np.ndarray], valid: np.ndarray, bg: BeamGrid, grid: Grid) -> list[np.ndarray]:
    """射束網格 → 劑量網格 (k, j, i) 的三線性內插；`valid` 外（空氣、cutout 板）的體素不參與，網格外是 0。"""
    ni, nj, nk = grid.size
    out = [np.zeros((nk, nj, ni), dtype=np.float64) for _ in values]
    inv = bg.rotation.T
    sx, sy, sz = bg.spacing
    wv = valid.astype(np.float32)
    filled = [np.where(valid, v, 0.0).astype(np.float32) for v in values]
    jj, ii = np.meshgrid(np.arange(nj), np.arange(ni), indexing="ij")
    for k in range(nk):
        p = grid.index_to_world(np.stack([ii, jj, np.full(ii.shape, k)], axis=-1).reshape(-1, 3).astype(np.float64))
        q = (p - bg.iso) @ inv.T
        fx = (q[:, 0] - bg.corner[0]) / sx - 0.5
        fy = (q[:, 1] - bg.corner[1]) / sy - 0.5
        fz = (bg.sad_mm - q[:, 2] - bg.top_mm) / sz - 0.5
        coords = [fz, fy, fx]
        den = map_coordinates(wv, coords, order=1, mode="constant", cval=0.0, prefilter=False)
        ok = den > 1e-3
        for o, f in zip(out, filled, strict=True):
            num = map_coordinates(f, coords, order=1, mode="constant", cval=0.0, prefilter=False)
            o[k] = np.where(ok, num / np.where(ok, den, 1.0), 0.0).reshape(nj, ni)
    return out


# ── 計算 ────────────────────────────────────────────────────────────────────────


def simulate_beam(tb: Any, bg: BeamGrid, em: eb.ElectronModel, n: int, *, batches: int = BATCHES, seed: int = 1,
                  progress: Any = None) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, float]:  # fmt: skip
    """射束網格上的電子與光子污染（各 `n` 個歷史）：(電子 Gy／歷史、1σ、光子 Gy／歷史、1σ、秒)。"""
    from .gpumc import transport

    lines, w = eb.spectrum_lines(em)
    pl, pw = eb.kramers_lines(em.photon_emax_mev)
    out: list[np.ndarray] = []
    seconds = 0.0
    for i, (particle, en, wt, sigma) in enumerate((("electron", lines, w, em.angular_sigma_rad),
                                                   ("photon", pl, pw, 0.0))):  # fmt: skip
        src = transport.Source("point", origin=(0.0, 0.0, -bg.top_mm), direction=(0.0, 0.0, 1.0), ex=(1.0, 0.0, 0.0),
                               ey=(0.0, 1.0, 0.0), hx=bg.aim_half_mm[0], hy=bg.aim_half_mm[1], energies_mev=en,
                               weights=wt, sad=bg.sad_mm, particle=particle, angular_sigma_rad=sigma)  # fmt: skip
        r = transport.simulate(tb, bg.mat, bg.rho, bg.spacing, bg.corner, src, n, batches=batches, seed=seed + i,
                               progress=(lambda f, i=i: progress((i + f) / 2)) if progress else None)  # fmt: skip
        seconds += r.seconds
        out += [transport.dose_gy_per_history(r.edep_mev, bg.rho, bg.spacing),
                transport.dose_gy_per_history(r.sigma_mev, bg.rho, bg.spacing)]  # fmt: skip
    return out[0], out[1], out[2], out[3], seconds


def water_axis(em: eb.ElectronModel, aperture_mm: list[list[float]], ssd_mm: float, histories: int, tb: Any,
               names: list[str], cache_dir: Path, *, seed: int = 1, half_width_mm: float = 2.0,
               ) -> tuple[np.ndarray, np.ndarray, np.ndarray, BeamGrid]:  # fmt: skip
    """水箱裡（機架 0、SSD `ssd_mm`）一個電子射束的劑量：(深度 mm、中心軸 Gy／MU、水裡的 Gy／MU (nz, ny, nx)、
    射束網格)。
    驗證用（cutout 的輸出因子、深度劑量、剖面）：MU 照 `calibration`，所以 10 × 10 SSD 100 的 dmax ＝ 0.01 Gy。"""
    from . import phantoms
    from .gpumc import tables

    hu, g = phantoms.water_box((400.0, 400.0, 400.0), 2.0, air_margin_mm=10.0)
    water = hu > -500  # 純水（跟擬合時的水假體同一個材質），外面空氣
    rho = np.where(water, 1.0, eb.AIR[1]).astype(np.float32)
    mat = np.where(water, tables.WATER, 0).astype(np.uint8)
    cps = [ControlPoint(m, 0.0, 0.0, 0.0, (-100.0, 100.0), (-100.0, 100.0)) for m in (0.0, 1.0)]
    beam = Beam(1, "W", em.nominal_mev, "STANDARD", 1000.0, (0.0, -200.0 - (ssd_mm - 1000.0), 0.0), "HFS", 1.0, cps,
                radiation_type="ELECTRON", aperture_mm=aperture_mm, ssd_mm=ssd_mm)  # fmt: skip
    bg = beam_grid(beam, em, rho, mat, g, names)
    cal = calibration(em, tb, names, cache_dir)
    de, _se, dg, _sg, _s = simulate_beam(tb, bg, em, histories, seed=seed)
    per_mu = cal["electrons_per_mu_mm2"] * 4 * bg.aim_half_mm[0] * bg.aim_half_mm[1]
    dose = (de + em.photon_weight * dg) * per_mu
    nz, ny, nx = dose.shape
    h = max(1, int(round(half_width_mm / bg.spacing[0])))
    axis = dose[:, ny // 2 - h : ny // 2 + h, nx // 2 - h : nx // 2 + h].mean(axis=(1, 2))
    w = bg.top_mm + (np.arange(nz) + 0.5) * bg.spacing[2]
    inside = w > ssd_mm
    return w[inside] - ssd_mm, axis[inside], dose[inside], bg


def run(inp: CalcInput, workdir: Any, progress: Any) -> CalcResult:
    from .engines import topas
    from .gpumc import tables

    t0 = time.time()
    data_dir = Path(workdir).parent.parent
    model = inp.beam_model
    histories = int(inp.options.get("histories") or DEFAULT_HISTORIES)
    seed = int(inp.options.get("seed") or 1)
    batches = max(1, int(inp.options.get("batches") or BATCHES))
    progress("preparing", 0.0, "physics tables")
    extra = (*tables.PATIENT_EXTRA, *eb.EXTRA)  # 植入物的編號跟光子一樣（水之後），電子的板接在後面
    tb = tables.build(data_dir / "gpumc", image=topas.IMAGE, g4data=topas.g4data(), extra=extra)
    names = [m[0] for m in tables.materials(extra)]
    conv = with_material_override(convert(inp.calibration, inp.ct_hu), inp.material_override, inp.override_density,
                                  PHOTON_IMPLANT_BASE)  # fmt: skip
    rho_ct, mat_ct = conv.density.astype(np.float32), conv.material.astype(np.uint8)
    beams = inp.delivery.beams
    total_mu = sum(b.mu for b in beams) or 1.0
    out_grid = inp.dose_grid
    ni, nj, nk = out_grid.size
    per_beam: dict[int, np.ndarray] = {}
    var_total = np.zeros((nk, nj, ni))
    split = bool(inp.options.get("decompose"))
    comps = {k: np.zeros((nk, nj, ni)) for k in COMPONENTS} if split else None
    notes: list[str] = []
    beam_info: list[dict[str, Any]] = []
    seconds = 0.0
    done = 0.0
    for beam in beams:
        if beam.mu <= 0:
            per_beam[beam.number] = np.zeros((nk, nj, ni), dtype=np.float32)
            continue
        em = electron_model(model, beam.energy_mv)
        progress("calibrating", 5.0 * done, f"MU calibration {em.nominal_mev:g} MeV")
        cal = calibration(em, tb, names, data_dir / "calibration")
        progress("preparing", 5.0 + 90.0 * done, beam.name)
        bg = beam_grid(beam, em, rho_ct, mat_ct, inp.ct_grid, names)
        share = beam.mu / total_mu
        n = max(MIN_HISTORIES_PER_BEAM, int(round(histories * share)))

        def prog(f: float, done: float = done, share: float = share, name: str = beam.name) -> None:
            progress("calculating", 5.0 + 90.0 * (done + share * f), name)

        de, se, dg, sg, sec = simulate_beam(tb, bg, em, n, batches=batches, seed=seed * 1000 + 2 * beam.number,
                                            progress=prog)  # fmt: skip
        seconds += sec
        per_mu = cal["electrons_per_mu_mm2"] * 4 * bg.aim_half_mm[0] * bg.aim_half_mm[1]
        scale = per_mu * beam.mu * inp.delivery.fractions
        dose = (de + em.photon_weight * dg) * scale
        var = (se**2 + (em.photon_weight * sg) ** 2) * scale**2
        valid = (bg.rho >= AIR_DENSITY_LIMIT) & (bg.mat != names.index("cerrobend")) & (bg.mat != names.index("lead"))
        extra = [de * scale, em.photon_weight * dg * scale] if split else []
        parts_out = to_dose_grid([dose, var, *extra], valid, bg, out_grid)
        d_out, v_out = parts_out[0], parts_out[1]
        if comps is not None:
            for k, part in zip(COMPONENTS, parts_out[2:], strict=True):
                comps[k] += part
        per_beam[beam.number] = d_out.astype(np.float32)
        var_total += v_out
        if bg.ssd_mm is not None and beam.ssd_mm and abs(bg.ssd_mm - beam.ssd_mm) > SSD_NOTE_MM:
            notes.append(f"{beam.name}：CT 上量到的 SSD {bg.ssd_mm:.0f} mm，計畫寫 {beam.ssd_mm:.0f} mm")
        app = beam.applicator or {}
        if app.get("defines_aperture") and app.get("opening_from") == "id":
            notes.append(f"{beam.name}：施源器的開口從名稱「{beam.applicator['id']}」讀出（cm）")
        beam_info.append({"number": beam.number, "energy_mev": em.nominal_mev, "electrons": n,
                          "electrons_per_mu": per_mu, "ssd_mm": bg.ssd_mm,
                          "cutout": {"material": bg.plate.material, "thickness_mm": bg.plate.thickness_mm,
                                     "lower_mm": bg.plate.lower_mm, "from_plan": beam.cutout is not None}
                          if bg.plate else None,
                          "grid": [int(s) for s in bg.mat.shape[::-1]]})  # fmt: skip
        if bg.plate:
            notes += bg.plate.notes
        done += share
    _c, rho_o, mat_o, pinfo = topas.patient_on_grid(inp)
    air = (rho_o < AIR_DENSITY_LIMIT) | (mat_o == 0)
    numbers = list(per_beam)
    dose = np.where(air, np.nan, np.sum([per_beam[n] for n in numbers], axis=0))
    sigma = np.where(air, np.nan, np.sqrt(var_total))
    with np.errstate(invalid="ignore", divide="ignore"):
        unc = np.where(dose > 0, sigma / dose, np.nan)
    unc = np.where(np.isnan(dose), np.nan, unc).astype(np.float32)
    return CalcResult(
        dose_gy=np.asarray(dose, dtype=np.float32),
        uncertainty=unc,
        per_beam_gy={n: np.where(air, np.nan, per_beam[n]).astype(np.float32) for n in numbers},
        components_gy={k: np.where(air, np.nan, v).astype(np.float32) for k, v in comps.items()} if comps else {},
        info={
            "engine": "gpu",
            "engine_version": ENGINE_VERSION,
            "seconds": round(time.time() - t0, 1),
            "seconds_transport": round(seconds, 1),
            "histories": int(sum(b["electrons"] for b in beam_info) * 2),
            "dose_quantity": "to medium",
            "calibration": pinfo,
            "physics": "rtgaia-gpumc: Geant4 opt4 tables, class II condensed history, mixed elastic scattering",
            "radiation_type": "ELECTRON",
            "electron_beams": beam_info,
            "air_voxels": int(air.sum()),
            "notes": [*NOTES, *notes],
        },
    )
