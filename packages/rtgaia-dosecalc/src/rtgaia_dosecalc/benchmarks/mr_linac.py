"""MR-Linac（靜磁場）的驗證題：迴旋半徑、Fano 測試、水–空氣–水的電子回流效應（ERE）與側向偏移（GPU 對 OpenTOPAS）。

`test_gpumc_magnetic.py` 用這裡的函式判定；`scripts/validate-mr-linac.py` 跑完整的表、寫報告。

* 迴旋半徑：近真空（水、密度 1e-5）裡的單能電子／正子沿 +z 出發、B 沿 +y → 沉積能量在 x–z 平面畫圓；
  加權的代數圓擬合 → 半徑與圓心。理論 r ＝ p／(0.2998·B)（mm、MeV/c、T）。
* Fano（Malkov & Rogers 2016 的平板版；Bouchard & Bielajew 2015 有磁場時射源要等向）：每單位質量均勻、等向的
  單能電子，水牆 ＋ 低密度水 ＋ 水牆，光子就地沉積 → 低密度層的劑量 ＝ E0 × 每單位質量的電子數。側向是一個 100 m
  的體素（無限大的板）。
* ERE：6 MV 能譜（Mohan）平行光束 5 × 5 cm，水 40 mm ／空氣 20 mm ／水（2 mm 體素），磁場垂直於射束；
  OpenTOPAS 用 `DipoleMagnet`（ClassicalRK4、delta chord 0.01 mm）放在病人的影像方塊上。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from .. import beam_models, phantoms
from ..ct_calibration import builtin_calibration
from ..delivery import Delivery
from ..engines import topas
from ..package import CalcInput

LORENTZ = 0.299792458


def gyroradius(tb: Any, b_t: float, e_mev: float, particle: str, *, histories: int = 2000) -> dict[str, float]:
    """近真空裡的圓 → `{radius, fit, centre_x}`（mm）；電子的圓心在 +x（F ＝ −e v × B）、正子在 −x。"""
    from ..gpumc import tables, transport

    r = float(np.sqrt(e_mev * (e_mev + 2 * tables.ME_MEV)) / (LORENTZ * b_t))
    vox = r / 40
    nx, nz = int(5 * r / vox), int(3 * r / vox)
    mat = np.full((nz, 1, nx), tables.WATER, np.uint8)
    rho = np.full(mat.shape, 1e-5, np.float32)
    corner = (-2.5 * r, -50.0, -1.5 * r)
    src = transport.Source("parallel", (0, 0, 0), (0, 0, 1), (1, 0, 0), (0, 1, 0), 1e-4, 1e-4, [e_mev], [1],
                           particle=particle)  # fmt: skip
    res = transport.simulate(tb, mat, rho, (vox, 100.0, vox), corner, src, histories, batches=2, seed=3,
                             field_t=(0.0, b_t, 0.0))  # fmt: skip
    w = res.edep_mev[:, 0, :].ravel()
    zz, xx = np.meshgrid(corner[2] + vox * (np.arange(nz) + 0.5), corner[0] + vox * (np.arange(nx) + 0.5),
                         indexing="ij")  # fmt: skip
    x, z = xx.ravel(), zz.ravel()
    a = np.stack([x, z, np.ones_like(x)], 1) * np.sqrt(w)[:, None]
    c, *_ = np.linalg.lstsq(a, (x * x + z * z) * np.sqrt(w), rcond=None)
    xc, zc = c[0] / 2, c[1] / 2
    return {"radius": r, "fit": float(np.sqrt(c[2] + xc * xc + zc * zc)), "centre_x": float(xc)}


def fano(
    tb: Any, field_t: tuple[float, float, float] | None, rho_gas: float, *, e_mev: float = 1.0, dz: float = 0.25,
    wall_mm: float = 8.0, gas_mm: float = 2.0, histories: int = 10_000_000, seed: int = 1,
    max_angle: float | None = None,
) -> dict[str, Any]:  # fmt: skip
    """平板 Fano 測試 → `{ratio, sigma, profile}`：低密度層的劑量 ÷ 理論值、1σ、每一層（含旁邊的牆）的比值。
    `field_t` None ＝ 沒有場的 kernel；(0, 0, 0) ＝ 磁場路徑在 0 T。"""
    from ..gpumc import tables, transport

    lateral = 1e5
    nzw, nzg = int(round(wall_mm / dz)), int(round(gas_mm / dz))
    nz = 2 * nzw + nzg
    mat = np.full((nz, 1, 1), tables.WATER, np.uint8)
    rho = np.ones(mat.shape, np.float32)
    rho[nzw : nzw + nzg] = rho_gas
    depth = nz * dz
    src = transport.Source("volume", (0, 0, depth / 2), (0, 0, 1), (1, 0, 0), (0, 1, 0), lateral / 2, lateral / 2,
                           [e_mev], [1], particle="electron", hz=depth / 2)  # fmt: skip
    kw = {} if max_angle is None else {"field_max_angle": max_angle}
    res = transport.simulate(tb, mat, rho, (lateral, lateral, dz), (-lateral / 2, -lateral / 2, 0.0), src, histories,
                             batches=10, seed=seed, field_t=field_t, photon_cut_mev=1e9, **kw)  # fmt: skip
    expected = e_mev / (lateral * lateral * depth / 1000.0)  # MeV／g 每個歷史（盒子裡最大密度 1）
    mass = rho[:, 0, 0].astype(np.float64) * lateral * lateral * dz / 1000.0
    dose = res.edep_mev[:, 0, 0] / mass / expected
    sig = res.sigma_mev[:, 0, 0] / mass / expected
    g = slice(nzw, nzw + nzg)
    return {
        "ratio": float(dose[g].mean()),
        "sigma": float(np.sqrt((sig[g] ** 2).sum()) / nzg),
        "profile": [float(v) for v in dose[nzw - 2 : nzw + nzg + 2]],
        "seconds": res.seconds,
    }


@dataclass
class EreCase:
    inp: CalcInput
    grid: Any
    codes: np.ndarray
    rho: np.ndarray
    mat: np.ndarray
    z0: float
    spacing: float


def ere_case(spacing: float = 2.0) -> EreCase:
    """水 160 mm 立方，深 40–60 mm 是空氣（−1000 HU）；射束從 −z 面外 1 mm 沿 +z。密度量化成 TOPAS 的 0.002 一格。"""
    hu, g = phantoms.water_box((160.0, 160.0, 160.0), spacing, air_margin_mm=0.0)
    depth = g.origin[2] + spacing * np.arange(g.size[2]) + 80.0
    hu[(depth >= 40.0) & (depth < 60.0)] = -1000.0
    inp = CalcInput(engine="topas", delivery=Delivery([], fractions=1), ct_hu=hu, ct_grid=g, dose_grid=g,
                    calibration=builtin_calibration(), beam_model=beam_models.demo_6x())  # fmt: skip
    codes, rho, mat, _ = topas.patient_on_grid(inp)
    bins = np.clip(np.rint(rho / topas.DENSITY_STEP), 1, topas.DENSITY_BINS - 1)
    rho_q = (bins * topas.DENSITY_STEP).astype(np.float32)
    return EreCase(inp, g, codes, rho_q, mat, float(g.origin[2] - spacing / 2 - 1.0), spacing)


def ere_gpu(tb: Any, case: EreCase, b_t: float, *, histories: int = 100_000_000, seed: int = 11) -> np.ndarray:
    """GPU：每個歷史的劑量（Gy），B 沿 +y。"""
    from ..gpumc import transport

    e, w = beam_models.spectrum_lines()
    g = case.grid
    corner = tuple(float(o - s / 2) for o, s in zip(g.origin, g.spacing, strict=True))
    src = transport.Source("parallel", (0.0, 0.0, case.z0), (0.0, 0.0, 1.0), (1.0, 0.0, 0.0), (0.0, 1.0, 0.0), 25.0,
                           25.0, list(e), list(w))  # fmt: skip
    r = transport.simulate(tb, case.mat, case.rho, tuple(g.spacing), corner, src, histories, seed=seed,
                           field_t=(0.0, b_t, 0.0) if b_t else None)  # fmt: skip
    return transport.dose_gy_per_history(r.edep_mev, case.rho, tuple(g.spacing))


def ere_topas(
    workdir: Path, case: EreCase, b_t: float, *, histories: int = 10_000_000, label: str = "mr-linac"
) -> np.ndarray:
    """OpenTOPAS：同一個假體與射源，`DipoleMagnet` 放在病人的影像方塊上（真空的世界裡沒有場）。"""
    workdir.mkdir(parents=True, exist_ok=True)
    case.codes.tofile(workdir / "patient.dat")
    e, w = beam_models.spectrum_lines()
    w = np.asarray(w) / np.sum(w)
    field = [] if b_t == 0 else [
        's:Ge/Patient/Field = "DipoleMagnet"', "u:Ge/Patient/MagneticFieldDirectionX = 0.0",
        "u:Ge/Patient/MagneticFieldDirectionY = 1.0", "u:Ge/Patient/MagneticFieldDirectionZ = 0.0",
        f"d:Ge/Patient/MagneticFieldStrength = {b_t} tesla", "d:Ge/Patient/FieldDeltaChord = 0.01 mm",
        "d:Ge/Patient/FieldStepMinimum = 0.01 mm",
    ]  # fmt: skip
    text = [
        topas.patient_parameters(case.inp, "patient.dat"), topas._common(topas.threads(), 7),
        "d:Ge/World/HLX = 1000 mm", "d:Ge/World/HLY = 1000 mm", "d:Ge/World/HLZ = 1000 mm",
        's:Ge/World/Material = "G4_Galactic"', *field,
        's:Ge/BeamPos/Type = "Group"', 's:Ge/BeamPos/Parent = "World"', f"d:Ge/BeamPos/TransZ = {case.z0} mm",
        's:So/B/Type = "Beam"', 's:So/B/Component = "BeamPos"', 's:So/B/BeamParticle = "gamma"',
        's:So/B/BeamPositionDistribution = "Flat"', 's:So/B/BeamPositionCutoffShape = "Rectangle"',
        "d:So/B/BeamPositionCutoffX = 25 mm", "d:So/B/BeamPositionCutoffY = 25 mm",
        's:So/B/BeamAngularDistribution = "None"', f"i:So/B/NumberOfHistoriesInRun = {histories}",
        's:Sc/Dose/OutputFile = "dose"', 's:So/B/BeamEnergySpectrumType = "Discrete"',
        f"dv:So/B/BeamEnergySpectrumValues = {len(e)} " + " ".join(f"{x:g}" for x in e) + " MeV",
        f"uv:So/B/BeamEnergySpectrumWeights = {len(w)} " + " ".join(f"{x:.6g}" for x in w),
    ]  # fmt: skip
    (workdir / "run.txt").write_text("\n".join(text) + "\n")
    topas.run_topas(workdir, "run.txt", label=label)
    s, _ = topas.read_dose(workdir / "dose.bin", case.codes.shape)
    return s / histories


def cax(d: np.ndarray, spacing: float, d0: float, d1: float) -> float:
    """中心軸（12 × 12 mm）在深度 (d0, d1) mm 的平均劑量。"""
    c = d.shape[2] // 2
    depth = spacing * (np.arange(d.shape[0]) + 0.5)
    sel = (depth > d0) & (depth < d1)
    return float(np.nanmean(d[sel, c - 3 : c + 3, c - 3 : c + 3]))


def centre(d: np.ndarray, spacing: float, x0: float, depth_mm: float) -> float:
    """深度 `depth_mm` 的 x 剖面（y 中央 12 mm 平均）50% 兩邊的中點（mm）。"""
    k, c = int(depth_mm / spacing), d.shape[1] // 2
    p = np.nanmean(d[k - 1 : k + 1, c - 3 : c + 3, :], axis=(0, 1))
    x = x0 + spacing * np.arange(len(p))
    m = np.nanmax(p) * 0.5
    i = int(np.argmax(p > m))
    j = len(p) - 1 - int(np.argmax(p[::-1] > m))
    left = x[i - 1] + (m - p[i - 1]) / (p[i] - p[i - 1]) * spacing
    right = x[j] + (p[j] - m) / (p[j] - p[j + 1]) * spacing
    return float((left + right) / 2)


ERE_REGIONS = {"water 15-35": (15, 35), "pre-interface 36-40": (36, 40), "post-interface 60-64": (60, 64),
               "rebuild 64-80": (64, 80), "deep 80-100": (80, 100)}  # fmt: skip


def ere_metrics(d0: np.ndarray, d1: np.ndarray, case: EreCase) -> dict[str, float]:
    """B／B0 在各深度區間的比值、20 與 90 mm 深的側向偏移（mm，+x ＝ F ＝ −e v × B 那側）。"""
    sp, x0 = case.spacing, float(case.grid.origin[0])
    out = {k: cax(d1, sp, a, b) / cax(d0, sp, a, b) for k, (a, b) in ERE_REGIONS.items()}
    for depth in (20.0, 90.0):
        out[f"shift {depth:g} mm"] = centre(d1, sp, x0, depth) - centre(d0, sp, x0, depth)
    return out
