"""GPU CCCS（逆向計畫的快速引擎，也是劑量計算的第二個演算法）—— 跟 GPU Monte Carlo 在同一個病人模型、同一個射束模型下
逐項比對。

要 NVIDIA GPU ＋ CuPy、OpenTOPAS 映像（物理表在它裡面的 Geant4 產生）；缺一樣就整檔略過（CI 也是）。驗的是：
* 點核：能量守恆（60 cm 水裡沉積 75–95%）、高能的核往前
* 參考條件（10 × 10、SSD 100）中心軸：1 cm 以後跟 Monte Carlo 差 ≤ 1.5%
* 水箱 10 × 10：深度劑量差 ≤ 2%、10 cm 深的剖面（射野內）≤ 2.5% 最大劑量
* 肺板（3–9 cm 深、−700 HU）3 × 3：≤ 3.5%（CCCS 在小射野、肺的界面高估，已知）
* 合成計畫（AP、LAT、VMAT 弧）：γ 3%/2 mm ≥ 99%、2%/2 mm ≥ 97%（參考 ＝ Monte Carlo）

已知限制（寫在 `cccs.engine` 的說明）：沒有電子污染，建成區前 5 mm 低 4–7%；核不隨深度硬化，FFF 深處低約 1%。

跑法：`uv run pytest packages/rtgaia-testbe/tests/test_cccs.py`（約 3 分鐘，第一次要產生物理表與點核）。
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest
from rtgaia_dosecalc import beam_models, gpumc, phantoms
from rtgaia_dosecalc.ct_calibration import builtin_calibration
from rtgaia_dosecalc.delivery import Beam, ControlPoint, Delivery
from rtgaia_dosecalc.engines import topas
from rtgaia_dosecalc.package import CalcInput

_GPU = gpumc.status()
_TOPAS = topas.status()
pytestmark = pytest.mark.skipif(
    not (_GPU["ready"] and _TOPAS["ready"]),
    reason=f"GPU 不能用：{_GPU.get('reason') or _TOPAS.get('reason')}",
)


@pytest.fixture(scope="module")
def data(tmp_path_factory) -> Path:  # type: ignore[no-untyped-def]
    d = tmp_path_factory.mktemp("cccs")
    (d / "work" / "x").mkdir(parents=True)
    return d


def _beam(model: dict, field: float, gantry: float = 0.0) -> Beam:
    h = field / 2
    return Beam(
        number=1, name="b", energy_mv=6, fluence_mode=model["fluence_mode"], sad_mm=1000.0,
        isocenter_lps=(0.0, 0.0, 0.0), patient_position="HFS", mu=100.0,
        control_points=[
            ControlPoint(0, gantry, 0, 0, (-h, h), (-h, h)), ControlPoint(100, gantry, 0, 0, (-h, h), (-h, h)),
        ],
    )  # fmt: skip


def _both(data: Path, model: dict, hu: np.ndarray, g, beams: list[Beam], **opts):  # type: ignore[no-untyped-def]
    from rtgaia_dosecalc.cccs import engine as cccs
    from rtgaia_dosecalc.gpumc import engine as mc

    inp = CalcInput(
        engine="x", delivery=Delivery(beams, fractions=1), ct_hu=hu, ct_grid=g, dose_grid=g,
        calibration=builtin_calibration(), beam_model=model, options={"histories": 400_000_000, **opts},
    )  # fmt: skip
    wd = data / "work" / "x"
    return mc.run(inp, wd, lambda *a: None).dose_gy, cccs.run(inp, wd, lambda *a: None).dose_gy


def test_kernels_conserve_energy_and_point_forward(data: Path) -> None:
    from rtgaia_dosecalc.cccs import kernels
    from rtgaia_dosecalc.gpumc import tables

    tb = tables.build(data / "gpumc", image=topas.IMAGE, g4data=topas.g4data())
    k = kernels.build(data / "cccs", tb)
    ck = k["ck"]
    totals = ck[:, :, -1].sum(axis=1)
    assert np.all((totals > 0.75) & (totals < 0.97)), totals
    i6 = list(kernels.ENERGIES_MEV).index(6.0)
    forward, backward = ck[i6, 0, -1] / (1 - np.cos(np.radians(6))), ck[i6, -1, -1] / (1 + np.cos(np.radians(130)))
    assert forward > 20 * backward, "6 MeV 的核往前（每單位立體角）"
    assert np.all(np.diff(ck, axis=2) >= -1e-12), "累積核不會往下"


def test_reference_depth_dose_matches_monte_carlo(data: Path) -> None:
    from rtgaia_dosecalc.cccs import engine as cccs
    from rtgaia_dosecalc.gpumc import engine as mc
    from rtgaia_dosecalc.gpumc import tables

    model = beam_models.demo_6x()
    tb = tables.build(data / "gpumc", image=topas.IMAGE, g4data=topas.g4data())
    mc.calibration(model, data / "calibration", tb)
    cccs.prepare(model, data)
    m = json.loads((data / "calibration" / f"{mc.calibration_key(model)}.json").read_text())
    c = json.loads((data / "calibration" / f"{cccs.calibration_key(model)}.json").read_text())
    mdd = np.asarray(m["depth_dose_gy"])
    mdd = mdd / np.max(np.convolve(mdd, np.ones(3) / 3, "same")[1:-1])
    zm = (np.arange(len(mdd)) + 0.5) * m["depth_step_mm"]
    cdd = np.asarray(c["depth_dose"])
    zc = (np.arange(len(cdd)) + 0.5) * c["depth_step_mm"]
    depths = np.arange(10, 251, 10)
    diff = np.interp(depths, zc, cdd) - np.interp(depths, zm, mdd)
    assert np.abs(diff).max() < 0.015, dict(zip(depths.tolist(), np.round(diff * 100, 2).tolist(), strict=True))
    assert abs(c["dmax_mm"] - m["dmax_mm"]) <= 4.0


def _cax_profile(dose: np.ndarray, g, depth_mm: float) -> tuple[np.ndarray, np.ndarray, np.ndarray]:  # type: ignore[no-untyped-def]
    nk, nj, ni = dose.shape
    kc, ic = nk // 2, ni // 2
    ys = g.origin[1] + np.arange(nj) * g.spacing[1]
    cax = np.nanmean(dose[kc - 2 : kc + 3, :, ic - 2 : ic + 3], axis=(0, 2))
    j = int(np.argmin(np.abs(ys - (-150.0 + depth_mm))))
    prof = np.nanmean(dose[kc - 2 : kc + 3, j - 2 : j + 3, :], axis=(0, 1))
    return ys, cax, prof


def test_water_and_lung_match_monte_carlo(data: Path) -> None:
    model = beam_models.demo_6x()
    hu, g = phantoms.water_box((300, 300, 300), 2.5, air_margin_mm=20)
    dm, dc = _both(data, model, hu, g, [_beam(model, 100)])
    ys, cm, pm = _cax_profile(dm, g, 100)
    _ys, cc, pc = _cax_profile(dc, g, 100)
    ref = np.nanmax(cm)
    y = -150.0 + np.arange(10, 201, 10)
    assert np.abs(np.interp(y, ys, cc) - np.interp(y, ys, cm)).max() / ref < 0.02
    xs = g.origin[0] + np.arange(dm.shape[2]) * g.spacing[0]
    infield = np.abs(xs) <= 40
    assert np.abs(pc[infield] - pm[infield]).max() / ref < 0.025, "Monte Carlo 本身在 10 cm 深的雜訊約 0.5–1%"
    hu, g = phantoms.slab(phantoms.LUNG_HU, spacing_mm=2.5)
    dm, dc = _both(data, model, hu, g, [_beam(model, 30)])
    ys, cm, _ = _cax_profile(dm, g, 100)
    _ys, cc, _ = _cax_profile(dc, g, 100)
    ref = np.nanmax(cm)
    assert np.abs(np.interp(y, ys, cc) - np.interp(y, ys, cm)).max() / ref < 0.035


def test_synthetic_plan_gamma_against_monte_carlo(data: Path, tmp_path: Path) -> None:
    import pydicom
    from rtgaia_core.gamma import GammaCriteria, gamma_3d
    from rtgaia_dosecalc.from_rtplan import read_delivery
    from rtgaia_geom import Grid
    from rtgaia_testbe.fixtures import synth_plan

    case = synth_plan.build(tmp_path)
    deliv, why = read_delivery(next((case.root / "RP").glob("*.dcm")))
    assert deliv is not None, why
    cts = [pydicom.dcmread(p) for p in case.root.rglob("*.dcm")]
    cts = sorted((d for d in cts if d.Modality == "CT"), key=lambda d: float(d.ImagePositionPatient[2]))
    hu = np.stack([d.pixel_array * float(d.RescaleSlope) + float(d.RescaleIntercept) for d in cts]).astype(np.float32)
    sp = (float(cts[0].PixelSpacing[1]), float(cts[0].PixelSpacing[0]),
          float(cts[1].ImagePositionPatient[2]) - float(cts[0].ImagePositionPatient[2]))  # fmt: skip
    org = tuple(float(v) for v in cts[0].ImagePositionPatient)
    g = Grid(size=(hu.shape[2], hu.shape[1], hu.shape[0]), spacing=sp, origin=org,  # type: ignore[arg-type]
             direction=(1, 0, 0, 0, 1, 0, 0, 0, 1), frame_of_reference_uid="x")  # fmt: skip
    dg = Grid(size=tuple(int(n * s / 2.5) for n, s in zip(g.size, sp, strict=True)), spacing=(2.5,) * 3,  # type: ignore[arg-type]
              origin=org, direction=g.direction, frame_of_reference_uid="x")  # fmt: skip
    from rtgaia_dosecalc.cccs import engine as cccs
    from rtgaia_dosecalc.gpumc import engine as mc

    inp = CalcInput(
        engine="x", delivery=deliv, ct_hu=hu, ct_grid=g, dose_grid=dg, calibration=builtin_calibration(),
        beam_model=beam_models.demo_6x(), options={"histories": 2_000_000_000, "calc_spacing_mm": None},
    )  # fmt: skip
    wd = data / "work" / "x"
    dm = mc.run(inp, wd, lambda *a: None).dose_gy
    res = cccs.run(inp, wd, lambda *a: None)
    assert res.info["engine"] == "cccs" and np.nanmax(res.uncertainty) == 0
    r3 = gamma_3d(dm, dg, res.dose_gy, dg, np.eye(4), GammaCriteria(dose_pct=3, dta_mm=2))
    r2 = gamma_3d(dm, dg, res.dose_gy, dg, np.eye(4), GammaCriteria(dose_pct=2, dta_mm=2))
    assert r3.stats["pass_rate"] >= 0.99, r3.stats
    assert r2.stats["pass_rate"] >= 0.97, r2.stats


def test_penumbra_and_small_field_on_the_planning_grid(data: Path) -> None:
    """逆向計畫預設的 4 mm 網格：10 × 10 的半影（80–20%，10 cm 深）跟 Monte Carlo 差 ≤ 0.6 mm（接收點附近不內插
    TERMA 之前寬 1.1 mm）；1 × 1 cm（jaw）相對 10 × 10 的輸出差 ≤ 3%。"""
    model = beam_models.demo_6x()
    hu, g = phantoms.water_box((240, 300, 240), 4.0, air_margin_mm=20)
    xs = g.origin[0] + np.arange(hu.shape[2]) * 4.0
    out = {}
    for field in (100, 10):
        dm, dc = _both(data, model, hu, g, [_beam(model, field)])
        out[field] = (dm, dc)
    nk, nj, ni = hu.shape
    j = int(np.argmin(np.abs(g.origin[1] + np.arange(nj) * 4.0 - (-150.0 + 100.0))))

    def pen(d: np.ndarray) -> float:
        p = d[nk // 2, j, ni // 2 :] / d[nk // 2, j, ni // 2]
        x = xs[ni // 2 :]
        return float(np.interp(-0.2, -p, x) - np.interp(-0.8, -p, x))

    def cax(d: np.ndarray) -> float:
        return float(np.nanmean(d[nk // 2 - 1 : nk // 2 + 2, j, ni // 2 - 1 : ni // 2 + 2]))

    dm, dc = out[100]
    assert abs(pen(dc) - pen(dm)) <= 0.6, (pen(dc), pen(dm))
    of_mc = cax(out[10][0]) / cax(dm)
    of_cccs = cax(out[10][1]) / cax(dc)
    assert abs(of_cccs / of_mc - 1) <= 0.03, (of_cccs, of_mc)
    # MLC 開的 1 × 1 cm（jaw ±10 mm）：葉片邊緣在 5 ＋ DLG／2 mm，不在像素格上 —— 通量圖的開口要照覆蓋比例算
    from rtgaia_testbe.fixtures.synth_plan import leaf_boundaries

    bounds = leaf_boundaries()
    inside = [bounds[i + 1] > -5 and bounds[i] < 5 for i in range(len(bounds) - 1)]
    a, b = [-5.0 if x else 0.0 for x in inside], [5.0 if x else 0.0 for x in inside]
    cps = [ControlPoint(0, 0, 0, 0, (-10, 10), (-10, 10), a, b), ControlPoint(100, 0, 0, 0, (-10, 10), (-10, 10), a, b)]
    mlc = Beam(number=1, name="m", energy_mv=6, fluence_mode=model["fluence_mode"], sad_mm=1000.0,
               isocenter_lps=(0.0, 0.0, 0.0), patient_position="HFS", mu=100.0, control_points=cps,
               leaf_boundaries_mm=bounds, mlc_devices=["MLCX"])  # fmt: skip
    mm, mc_ = _both(data, model, hu, g, [mlc])
    assert abs((cax(mc_) / cax(dc)) / (cax(mm) / cax(dm)) - 1) <= 0.03


def test_dose_grid_covering_part_of_the_patient_keeps_the_attenuation(data: Path) -> None:
    """水箱（y −150…150 mm）、AP 射束從 y ＝ −150 進來；劑量網格只蓋 y ＞ 0 的深處（TPS 的網格常常只蓋靶區附近）：
    模擬範圍要擴大到整個病人 —— 深處的劑量跟網格蓋全部時一樣（以前網格外當空氣，前半段水沒有衰減，劑量高一倍）。"""
    from rtgaia_dosecalc.cccs import engine as cccs
    from rtgaia_geom import Grid

    model = beam_models.demo_6x()
    ident = (1, 0, 0, 0, 1, 0, 0, 0, 1)
    g = Grid(size=(60, 90, 30), spacing=(4.0, 4.0, 4.0), origin=(-118.0, -178.0, -58.0), direction=ident,
             frame_of_reference_uid="w")  # fmt: skip
    ys = g.origin[1] + np.arange(90) * 4.0
    hu = np.full((30, 90, 60), -1000.0, dtype=np.float32)
    hu[:, (ys > -150) & (ys < 150), :] = 0.0
    half = Grid(size=(30, 30, 15), spacing=(4.0, 4.0, 4.0), origin=(-58.0, 2.0, -28.0), direction=ident,
                frame_of_reference_uid="w")  # fmt: skip
    beam = _beam(model, 100.0)
    out = {}
    for name, dg in (("full", g), ("half", half)):
        inp = CalcInput(engine="cccs", delivery=Delivery([beam], fractions=1), ct_hu=hu, ct_grid=g, dose_grid=dg,
                        calibration=builtin_calibration(), beam_model=model, options={})  # fmt: skip
        res = cccs.run(inp, data / "work" / name, lambda *a: None)
        out[name] = (res.dose_gy, dg, res.info["notes"])
    full, g_full, _n = out["full"]
    part, g_half, notes = out["half"]
    # 同一個點（x ＝ 2、y ＝ 50、z ＝ 2 mm）
    def at(dose: np.ndarray, grid: Grid) -> float:  # type: ignore[no-untyped-def]
        i, j, k = (int(round((v - grid.origin[a]) / grid.spacing[a])) for a, v in enumerate((2.0, 50.0, 2.0)))
        return float(dose[k, j, i])

    assert at(part, g_half) == pytest.approx(at(full, g_full), rel=0.01)
    assert topas.EXTENDED_NOTE in notes
