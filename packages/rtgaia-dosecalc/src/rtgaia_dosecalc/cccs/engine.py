"""CCCS 劑量引擎 `cccs`：`run(input, workdir, progress) -> CalcResult`，跟 Monte Carlo 引擎同一個介面、同一份病人模型
（`topas.patient_on_grid`）與射束模型參數。

* 每個射束切成控制點之間的小段（`topas._states`，弧每 2°）；弧把相鄰 `SECTOR_DEG` 以內的小段的 TERMA 加在一起，
  用這一扇區的平均方向卷積一次（核的方向誤差 ≤ 扇區的一半）。
* 核：多能譜的累積核（`kernels.polyenergetic`），能譜取水中 `KERNEL_DEPTH_MM` 深處（硬化的平均）。
* MU 校正：參考條件（同 Monte Carlo：10 × 10、SSD ＝ SAD、水中 dmax）算出每 MU 的相對劑量 → `gy_per_mu`。快取。
* 確定性的計算：沒有統計不確定度（不確定度圖是 0）。

**限制**（逆向計畫用它做最佳化，最後的劑量用 Monte Carlo 算並修正）：沒有電子污染（建成區偏低）、核不隨深度與
離軸變化、核的方向用扇區（或射束）的中心軸、異質用密度縮放（O'Connor）。
"""

from __future__ import annotations

import dataclasses
import json
import time
from pathlib import Path
from typing import Any

import numpy as np

from .. import beam_models
from ..delivery import Beam, bld_to_lps
from ..engines import topas
from ..package import CalcInput, CalcResult, split_air
from . import fluence, gpu, kernels

ENGINE_VERSION = "rtgaia-cccs 4"
SECTOR_DEG = 10.0
KERNEL_DEPTH_MM = 100.0
CALIBRATION_SPACING_MM = 2.0
NOTE = "CCCS（collapsed cone，GPU）：核用 RT-Gaia 的 Monte Carlo 在水裡產生；沒有電子污染（建成區偏低）、異質用密度縮放"


@dataclasses.dataclass
class Prepared:
    """一個射束模型在這台機器上算 CCCS 要的東西（核、能譜、穿透、MU 校正）。"""

    model: dict[str, Any]
    tb: Any
    ck: np.ndarray
    radii_r0: float
    radii_h: float
    zenith_edges: np.ndarray
    spectrum: gpu.Spectrum
    transmissions: dict[str, float]
    ref_mean: float
    raw_per_mu: float = 1.0
    """參考條件 dmax 的相對劑量 ÷ 1 MU；Gy ＝ 相對劑量 × gy_per_mu ÷ raw_per_mu。"""


def prepare(model: dict[str, Any], data_dir: Path, *, progress: Any = None) -> Prepared:
    from ..gpumc import tables

    tb = tables.build(data_dir / "gpumc", image=topas.IMAGE, g4data=topas.g4data(), extra=tables.PATIENT_EXTRA)
    kern = kernels.build(
        data_dir / "cccs", tb, progress=(lambda f: progress("preparing", f, "kernels")) if progress else None
    )
    p = model["params"]
    e, w = np.asarray(p["spectrum_mev"]), np.asarray(p["spectrum_weights"])
    prep = Prepared(
        model=model, tb=tb, ck=kernels.polyenergetic(kern, tb, e, w, KERNEL_DEPTH_MM), radii_r0=kernels.R0_MM,
        radii_h=kernels.H, zenith_edges=np.asarray(kern["zenith_edges"]), spectrum=gpu.Spectrum.build(tb, e, w),
        transmissions=fluence.device_transmissions(model, tb), ref_mean=fluence.reference_mean(model, 1000.0),
    )  # fmt: skip
    prep.raw_per_mu = calibration(prep, data_dir / "calibration")
    return prep


def calibration_key(model: dict[str, Any]) -> str:
    version = ENGINE_VERSION.replace(" ", "_")
    return f"cccs-{model['model_id']}-{beam_models.model_hash(model)}-{version}-k{kernels.KERNELS_VERSION}"


def calibration(prep: Prepared, cache_dir: Path) -> float:
    """參考條件（10 × 10、SSD ＝ SAD、水箱 40 × 30 × 40 cm、表面在等中心）中心軸 dmax 的相對劑量（每 MU）。快取。"""
    cache_dir.mkdir(parents=True, exist_ok=True)
    cached = cache_dir / f"{calibration_key(prep.model)}.json"
    if cached.exists():
        return float(json.loads(cached.read_text(encoding="utf-8"))["raw_per_mu"])
    sp = CALIBRATION_SPACING_MM
    shape = (int(400 / sp), int(300 / sp), int(400 / sp))  # (z, y, x)
    from ..gpumc import tables

    mat = np.full(shape, tables.WATER, dtype=np.uint8)
    rho = np.ones(shape, dtype=np.float32)
    corner = (-200.0, 0.0, -200.0)
    ref = topas.reference_beam(prep.model)
    dose_raw = beam_dose(prep, ref, rho, mat, (sp, sp, sp), corner)
    nz, ny, nx = shape
    axis = dose_raw[nz // 2 - 2 : nz // 2 + 2, :, nx // 2 - 2 : nx // 2 + 2].mean(axis=(0, 2))
    smooth = np.convolve(axis, np.ones(3) / 3, mode="same")
    j = int(np.argmax(smooth[1:-1])) + 1
    raw = float(smooth[j])
    doc = {
        "model_id": prep.model["model_id"],
        "engine_version": ENGINE_VERSION,
        "dmax_mm": (j + 0.5) * sp,
        "raw_per_mu": raw,
        "depth_dose": [float(x / raw) for x in axis],
        "depth_step_mm": sp,
    }
    cached.write_text(json.dumps(doc), encoding="utf-8")
    return raw


def _sectors(beam: Beam) -> list[list[tuple[Any, float]]]:
    states = topas._states(beam)
    out: list[list[tuple[Any, float]]] = []
    for cp, mu in states:
        if out:
            g0 = out[-1][0][0].gantry_deg
            dg = abs(((cp.gantry_deg - g0 + 180.0) % 360.0) - 180.0)
            if dg <= SECTOR_DEG and cp.couch_deg == out[-1][0][0].couch_deg:
                out[-1].append((cp, mu))
                continue
        out.append([(cp, mu)])
    return out


def _same_angle(sec: list[tuple[Any, float]]) -> list[list[tuple[Any, float]]]:
    """一個扇區裡連續、機架／准直器／床角都一樣的狀態分成一組。"""
    out: list[list[tuple[Any, float]]] = []
    key0 = None
    for state, mu in sec:
        key = (round(state.gantry_deg, 6), round(state.collimator_deg, 6), round(state.couch_deg, 6))
        if out and key == key0:
            out[-1].append((state, mu))
        else:
            out.append([(state, mu)])
            key0 = key
    return out


def beam_dose(
    prep: Prepared, beam: Beam, rho: np.ndarray, mat: np.ndarray, spacing: tuple[float, ...], corner: tuple[float, ...],
    *, grid: gpu.Grid3 | None = None, progress: Any = None,
) -> np.ndarray:  # fmt: skip
    """一個射束的相對劑量（MU 已乘進去，還沒換成 Gy）。"""
    import cupy as cp

    g = grid if grid is not None else gpu.Grid3.upload(rho, mat, spacing, corner)
    out = g.zeros()
    sectors = _sectors(beam)
    for si, sec in enumerate(sectors):
        T = g.zeros()
        axis = np.zeros(3)
        for group in _same_angle(sec):
            # 同一個角度（step-and-shoot 的開口、sliding window 的控制點）：通量圖畫在同一張上相加，TERMA 只算一次
            # （TERMA 對通量是線性的、幾何一樣 → 結果一樣，只是快很多）
            state0 = group[0][0]
            weighted = [(state, mu / topas.backscatter_factor(prep.model, state)) for state, mu in group]
            fm = fluence.fluence_map_group(beam, weighted, prep.model, prep.transmissions, ref_mean=prep.ref_mean)
            mu_sum = sum(mu for _state, mu in group)
            r = bld_to_lps(state0.gantry_deg, state0.collimator_deg, state0.couch_deg, beam.patient_position)
            src = beam.source_lps(state0)
            gpu.terma(g, T, prep.spectrum, rot=r, source=src, iso=beam.isocenter_lps, sad=beam.sad_mm, fluence=fm)
            ray = np.asarray(beam.isocenter_lps) - src
            axis += mu_sum * ray / np.linalg.norm(ray)
        dirs, cones, w = gpu.directions(axis, prep.zenith_edges)
        gpu.dose(g, out, T, prep.ck, prep.radii_r0, prep.radii_h, dirs, cones, w)
        if progress is not None:
            progress((si + 1) / len(sectors))
    return cp.asnumpy(out)


def static_dose(prep: Prepared, g: gpu.Grid3, geom: Any, fm: fluence.FluenceMap, out: Any = None) -> Any:
    """一個靜態方向、任意通量圖（每 MU 的通量 × MU）的相對劑量（GPU 陣列，加到 `out`）。`geom` 要有
    `rotation()`、`source_lps()`、`isocenter_lps`、`sad_mm`（`planning.beamlets.BeamGeometry`）。"""
    out = g.zeros() if out is None else out
    T = g.zeros()
    src = geom.source_lps()
    gpu.terma(g, T, prep.spectrum, rot=geom.rotation(), source=src, iso=geom.isocenter_lps, sad=geom.sad_mm, fluence=fm)
    dirs, cones, w = gpu.directions(np.asarray(geom.isocenter_lps) - src, prep.zenith_edges)
    gpu.dose(g, out, T, prep.ck, prep.radii_r0, prep.radii_h, dirs, cones, w)
    return out


def gy_per_raw(prep: Prepared, fractions: int = 1) -> float:
    return float(prep.model["calibration"]["gy_per_mu"]) / prep.raw_per_mu * fractions


def run(inp: CalcInput, workdir: Any, progress: Any) -> CalcResult:
    t0 = time.time()
    out_dir = Path(workdir)
    data_dir = out_dir.parent.parent
    progress("preparing", 0.0, "kernels")
    prep = prepare(inp.beam_model, data_dir, progress=progress)
    out_grid = inp.dose_grid
    grid = topas.calc_grid(out_grid, inp.options.get("calc_spacing_mm"), ct_hu=inp.ct_hu,
                           ct_grid=inp.ct_grid)
    inp = dataclasses.replace(inp, dose_grid=grid)
    _codes, rho, mat, pinfo = topas.patient_on_grid(inp)
    corner = tuple(float(o - s / 2) for o, s in zip(grid.origin, grid.spacing, strict=True))
    g = gpu.Grid3.upload(rho, mat, tuple(grid.spacing), corner)
    beams = inp.delivery.beams
    total_mu = sum(b.mu for b in beams) or 1.0
    gy_per_raw = float(inp.beam_model["calibration"]["gy_per_mu"]) / prep.raw_per_mu
    per_beam: dict[int, np.ndarray] = {}
    done = 0.0
    for beam in beams:
        share = beam.mu / total_mu

        def prog(f: float, done: float = done, share: float = share, name: str = beam.name) -> None:
            progress("calculating", 5.0 + 90.0 * (done + share * f), name)

        raw = beam_dose(prep, beam, rho, mat, tuple(grid.spacing), corner, grid=g, progress=prog)
        per_beam[beam.number] = (raw * gy_per_raw * inp.delivery.fractions).astype(np.float32)
        done += share
    air = (rho < topas.AIR_DENSITY_LIMIT) | (mat == 0)
    numbers = list(per_beam)
    total = np.sum(list(per_beam.values()), axis=0)
    dose, air_dose = split_air(total, air)
    per_list = [np.where(air, np.nan, per_beam[n]) for n in numbers]
    if grid is not out_grid:
        dose, *per_list = topas.to_output([dose, *per_list], grid, out_grid)
        # 空氣的值自己內插（跟上面一起的話，權重只算有劑量的體素，空氣就全沒了）
        (total,) = topas.to_output([total], grid, out_grid)
        _c, rho_o, mat_o, _i = topas.patient_on_grid(dataclasses.replace(inp, dose_grid=out_grid))
        air = (rho_o < topas.AIR_DENSITY_LIMIT) | (mat_o == 0)
        dose = np.where(air, np.nan, dose)
        air_dose = np.where(air, total, np.nan)
        per_list = [np.where(air, np.nan, v) for v in per_list]
    unc = np.where(np.isnan(dose), np.nan, 0.0).astype(np.float32)
    return CalcResult(
        dose_gy=np.asarray(dose, dtype=np.float32),
        uncertainty=unc,
        per_beam_gy={n: v.astype(np.float32) for n, v in zip(numbers, per_list, strict=True)},
        air_dose_gy=np.asarray(air_dose, dtype=np.float32),
        info={
            "engine": "cccs",
            "engine_version": ENGINE_VERSION,
            "seconds": round(time.time() - t0, 1),
            "histories": 0,
            "dose_quantity": "to medium",
            "calibration": pinfo,
            "physics": "collapsed cone convolution/superposition, kernels from rtgaia-gpumc in water, density scaling",
            "calc_grid": {"size": list(grid.size), "spacing_mm": list(grid.spacing)},
            "notes": [topas.AIR_NOTE, NOTE, *topas.extended_notes(grid, out_grid)],
        },
    )
